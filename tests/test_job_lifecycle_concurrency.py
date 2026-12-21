"""任务生命周期与并发端点用例（阶段 3 / R4）。"""

import io
import json
import os
import shutil
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_store import COMPLETED, FAILED, PROCESSING, QUEUED, STOPPED  # noqa: E402


def _auth_headers(dev_login):
    """登录并返回 (请求头, 用户)，用于需要归属的任务控制接口。"""
    token, user = dev_login()
    return {"Authorization": f"Bearer {token}"}, user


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


def test_status_error_message_is_sanitized(client, app_module, dev_login):
    headers, user = _auth_headers(dev_login)
    job_id = f"stage3-error-{uuid.uuid4()}"
    _create_job(
        app_module,
        job_id,
        status=FAILED,
        error="Traceback (most recent call last):\n  File \"/srv/app.py\", line 1\nRuntimeError: secret",
        current_step="处理出错",
        user_id=user["id"],
    )
    try:
        resp = client.get(f"/api/status/{job_id}", headers=headers)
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


def test_stop_keeps_stopped_status_after_late_worker_write(client, app_module, dev_login):
    headers, user = _auth_headers(dev_login)
    job_id = f"stage3-stop-{uuid.uuid4()}"
    _create_job(app_module, job_id, status=PROCESSING, progress=40, user_id=user["id"])

    try:
        resp = client.post(f"/api/stop/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.get(job_id)["status"] == STOPPED

        # 模拟停止后工作线程迟到的完成回写
        assert app_module.job_store.set_status(job_id, COMPLETED, progress=100) is False
        assert app_module.job_store.update(job_id, progress=100) is False

        status = client.get(f"/api/status/{job_id}", headers=headers).get_json()
        assert status["status"] == STOPPED
        assert status["progress"] == 40
    finally:
        _delete_job(app_module, job_id)


def test_delete_cancels_worker_waits_and_removes_job(client, app_module, dev_login):
    headers, user = _auth_headers(dev_login)
    job_id = f"stage3-delete-{uuid.uuid4()}"
    _create_job(app_module, job_id, status=PROCESSING, progress=10, user_id=user["id"])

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

    resp = client.delete(f"/api/delete/{job_id}", headers=headers)
    assert resp.status_code == 200, resp.get_data(as_text=True)

    assert thread.is_alive() is False, "delete 应在超时内等待工作线程退出"
    assert late_writes == [False], "删除后的迟到写入应被安全丢弃"
    assert app_module.job_store.contains(job_id) is False
    assert app_module.job_store.is_deleted(job_id) is True, "真实任务删除后墓碑应保留"
    assert app_module.job_store.create(job_id, {"status": QUEUED}) is False
    assert client.get(f"/api/status/{job_id}", headers=headers).status_code == 404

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
                resp = client.get(f"/api/status/{job_id}", headers=headers)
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
        assert client.get(f"/api/status/{job_id}", headers=headers).status_code == 404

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


def test_delete_during_slow_persistence_leaves_no_ghost(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch
):
    """慢上传超过取消超时后删除：不得留下 user_skills 行、配额扣减或孤儿对象（B1）。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    uploaded_keys = []
    storage_root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    upload_started = threading.Event()

    # 本用例只验证持久化阶段被删除，不验证离线 LLM 重试：让不可用模型立刻失败，
    # 避免 3 次调用 × 内外层退避（约 20+ 秒）把进入持久化的时间拖到等待上限。
    from llm.local_llm import LocalLLMClient

    def fail_fast_invoke(self, *args, **kwargs):
        raise ConnectionError("offline LLM disabled in lifecycle test")

    monkeypatch.setattr(LocalLLMClient, "invoke", fail_fast_invoke)

    def slow_upload(user_id, job_id, output_dir):
        # 进入 upload_job_outputs 即持久化开始的明确事件，替代轮询 progress 猜时间窗
        upload_started.set()
        # 先把产物读进内存，模拟“上传已开始但尚未落地”
        zip_bytes = (output_dir / "skills_output.zip").read_bytes()
        metadata_bytes = (output_dir / "metadata.json").read_bytes()
        time.sleep(2.0)
        zip_dest = storage_root / f"skills/{user_id}/{job_id}/output.zip"
        meta_dest = storage_root / f"skills/{user_id}/{job_id}/metadata.json"
        zip_dest.parent.mkdir(parents=True, exist_ok=True)
        zip_dest.write_bytes(zip_bytes)
        meta_dest.write_bytes(metadata_bytes)
        keys = {
            "zip_key": f"skills/{user_id}/{job_id}/output.zip",
            "metadata_key": f"skills/{user_id}/{job_id}/metadata.json",
        }
        uploaded_keys.extend(keys.values())
        return keys

    monkeypatch.setattr(app_module, "upload_job_outputs", slow_upload)
    monkeypatch.setattr(app_module, "JOB_CANCEL_TIMEOUT", 0.5)

    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(small_pdf), "stage3-slow.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]
    worker = app_module.job_store.get_thread(job_id)
    assert worker is not None

    # 有界等待明确的持久化事件（progress=98 在调用 upload_job_outputs 前写入）
    assert upload_started.wait(30), "worker 未进入持久化阶段（upload_job_outputs 未开始）"
    status = client.get(f"/api/status/{job_id}", headers=headers)
    assert status.status_code == 200, status.get_data(as_text=True)
    progress = status.get_json().get("progress", 0)
    assert progress >= 98, f"持久化已开始但进度未到 98: {progress}"

    resp = client.delete(f"/api/delete/{job_id}", headers=headers)
    assert resp.status_code == 200, resp.get_data(as_text=True)

    worker.join(15)
    assert worker.is_alive() is False
    assert uploaded_keys, "慢上传阶段应在删除后完成并触发清理"

    # 不应有幽灵 user_skills 行，配额也不应变化
    rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
    assert rows == []
    users = db_client.table("users").select("*").eq("id", user["id"]).execute().data
    assert users[0]["remaining_tasks"] == 10
    assert users[0]["total_tasks_used"] == 0

    # 上传过程中产生的 S3/本地对象与原始文件都不能残留
    for key in uploaded_keys:
        assert not (storage_root / key).exists(), f"孤儿对象: {key}"
    original_dir = storage_root / "uploads" / user["id"] / job_id
    assert not original_dir.exists() or not any(
        path.is_file() for path in original_dir.rglob("*")
    ), "原始文件对象残留"

    assert app_module.job_store.contains(job_id) is False
    assert client.get(f"/api/status/{job_id}", headers=headers).status_code == 404


def test_delete_window_does_not_resurrect_job(
    client, flask_app, app_module, dev_login, monkeypatch
):
    """删除窗口内轮询不得按残留 metadata 把任务复活（N1）。"""
    headers, user = _auth_headers(dev_login)
    job_id = f"stage3-resurrect-{uuid.uuid4()}"
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps({"source": "book.pdf", "total_skills": 1}),
        encoding="utf-8",
    )
    _create_job(
        app_module,
        job_id,
        status=PROCESSING,
        progress=50,
        current_step="正在打包",
        output_file=str(output_dir / "skills_output.zip"),
        user_id=user["id"],
    )

    monkeypatch.setattr(app_module, "JOB_CANCEL_TIMEOUT", 0.1)
    real_rmtree = shutil.rmtree

    def slow_rmtree(path, *args, **kwargs):
        time.sleep(0.4)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", slow_rmtree)

    errors = []

    def delete_call():
        thread_client = flask_app.test_client()
        resp = thread_client.delete(f"/api/delete/{job_id}", headers=headers)
        if resp.status_code != 200:
            errors.append(f"{resp.status_code} {resp.get_data(as_text=True)}")

    thread = threading.Thread(target=delete_call, daemon=True)
    thread.start()

    observed = []
    deadline = time.time() + 3
    while thread.is_alive() and time.time() < deadline:
        resp = client.get(f"/api/status/{job_id}", headers=headers)
        observed.append(resp.status_code if resp.status_code == 404 else resp.get_json()["status"])
        time.sleep(0.02)
    thread.join(5)

    assert thread.is_alive() is False
    assert not errors, errors
    assert "completed" not in observed, f"删除窗口内任务被复活: {observed}"
    assert app_module.job_store.contains(job_id) is False
    assert client.get(f"/api/status/{job_id}", headers=headers).status_code == 404

    # 墓碑：即使残留 metadata 被重建，也不能再恢复
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps({"source": "book.pdf", "total_skills": 1}),
        encoding="utf-8",
    )
    try:
        resp = client.get(f"/api/status/{job_id}", headers=headers)
        assert resp.status_code == 404, resp.get_data(as_text=True)
        assert app_module.job_store.contains(job_id) is False
    finally:
        real_rmtree(output_dir, ignore_errors=True)


def test_delete_removes_job_restored_after_snapshot(
    client, app_module, dev_login, app_env, phone_factory, monkeypatch
):
    """delete 取快照后 /api/status 并发恢复的记录，也必须在结束时被移除。

    该任务只存在于磁盘（无 store 记录、无 DB 记录），无法解析归属，
    只有管理员能清理，因此这里用管理员账号发起删除。
    """
    admin_phone = phone_factory()
    app_env(ADMIN_PHONES=admin_phone)
    token, _user = dev_login(phone=admin_phone)
    headers = {"Authorization": f"Bearer {token}"}

    job_id = f"stage3-restore-race-{uuid.uuid4()}"
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps({"source": "book.pdf", "total_skills": 1}),
        encoding="utf-8",
    )
    assert app_module.job_store.contains(job_id) is False

    original_mark_deleted = app_module.job_store.mark_deleted

    def mark_after_status_restore(target_job_id):
        # delete 已经取到 job=None，此时 status 按磁盘 metadata 恢复任务
        resp = client.get(f"/api/status/{target_job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.contains(target_job_id) is True
        original_mark_deleted(target_job_id)

    monkeypatch.setattr(app_module.job_store, "mark_deleted", mark_after_status_restore)

    try:
        resp = client.delete(f"/api/delete/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.contains(job_id) is False
        assert client.get(f"/api/status/{job_id}", headers=headers).status_code == 404
    finally:
        app_module.job_store.delete(job_id)
        shutil.rmtree(output_dir, ignore_errors=True)


def test_stop_and_complete_race_has_single_terminal(
    flask_app, app_module, dev_login
):
    """两个并发 stop 只有一个 200；stop 与 complete 竞争只产生一个终态。"""
    headers, user = _auth_headers(dev_login)
    job_id = f"stage3-double-stop-{uuid.uuid4()}"
    _create_job(app_module, job_id, status=PROCESSING, progress=30, user_id=user["id"])

    barrier = threading.Barrier(2)

    def stop_call(target_job_id):
        thread_client = flask_app.test_client()
        barrier.wait()
        return thread_client.post(f"/api/stop/{target_job_id}", headers=headers).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(stop_call, job_id) for _ in range(2)]
        codes = sorted(future.result() for future in futures)

    assert codes == [200, 400], codes
    assert app_module.job_store.get(job_id)["status"] == STOPPED
    _delete_job(app_module, job_id)

    job_id = f"stage3-stop-complete-{uuid.uuid4()}"
    _create_job(app_module, job_id, status=PROCESSING, progress=60, user_id=user["id"])
    barrier = threading.Barrier(2)

    def stop_racing():
        thread_client = flask_app.test_client()
        barrier.wait()
        return thread_client.post(f"/api/stop/{job_id}", headers=headers).status_code

    def complete_racing():
        barrier.wait()
        return app_module.job_store.set_status(job_id, COMPLETED, progress=100)

    with ThreadPoolExecutor(max_workers=2) as executor:
        stop_future = executor.submit(stop_racing)
        complete_future = executor.submit(complete_racing)
        stop_code = stop_future.result()
        complete_ok = complete_future.result()

    final_status = app_module.job_store.get(job_id)["status"]
    assert final_status in (STOPPED, COMPLETED)
    assert (stop_code == 200) is (final_status == STOPPED), (
        f"stop={stop_code}, complete={complete_ok}, final={final_status}"
    )
    assert complete_ok is (final_status == COMPLETED)

    # 终态唯一，之后不再接受反向迁移
    opposite = COMPLETED if final_status == STOPPED else STOPPED
    assert app_module.job_store.set_status(job_id, opposite) is False
    assert app_module.job_store.get(job_id)["status"] == final_status
    _delete_job(app_module, job_id)


def test_queued_stop_and_delete_leave_no_dirs_or_noise(
    client, app_module, dev_login, monkeypatch
):
    """queued 未启动即 stop / delete：状态正确、无空目录、无异常日志。"""
    headers, user = _auth_headers(dev_login)
    captured_logs = []
    original_safe_log = app_module.safe_log

    def recording_safe_log(message):
        captured_logs.append(str(message))
        original_safe_log(message)

    monkeypatch.setattr(app_module, "safe_log", recording_safe_log)

    stop_job_id = f"stage3-queued-stop-{uuid.uuid4()}"
    stop_dir = app_module.OUTPUT_FOLDER / stop_job_id
    _create_job(app_module, stop_job_id, status=QUEUED, user_id=user["id"])
    try:
        resp = client.post(f"/api/stop/{stop_job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.get(stop_job_id)["status"] == STOPPED
        assert not stop_dir.exists(), "stop 不应创建输出目录"
        assert client.get(
            f"/api/status/{stop_job_id}", headers=headers
        ).get_json()["status"] == STOPPED
    finally:
        _delete_job(app_module, stop_job_id)

    delete_job_id = f"stage3-queued-delete-{uuid.uuid4()}"
    delete_dir = app_module.OUTPUT_FOLDER / delete_job_id
    delete_dir.mkdir(parents=True, exist_ok=True)  # 模拟启动早期留下的空目录
    _create_job(app_module, delete_job_id, status=QUEUED, user_id=user["id"])
    try:
        resp = client.delete(f"/api/delete/{delete_job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.contains(delete_job_id) is False
        assert not delete_dir.exists(), "delete 应清掉空输出目录"
        assert client.get(f"/api/status/{delete_job_id}", headers=headers).status_code == 404
    finally:
        shutil.rmtree(delete_dir, ignore_errors=True)

    noise = [
        message
        for message in captured_logs
        if "KeyError" in message or "RuntimeError" in message or "Traceback" in message
    ]
    assert not noise, noise


def test_unknown_delete_ids_do_not_grow_tombstones(client, app_module, dev_login):
    """未鉴权 DELETE 一律 401；已登录但对未知 id 的 DELETE 不得放大墓碑集合。"""
    before = len(app_module.job_store._deleted)
    assert client.delete(f"/api/delete/anon-{uuid.uuid4()}").status_code == 401

    headers, _user = _auth_headers(dev_login)
    for _ in range(500):
        resp = client.delete(f"/api/delete/anon-{uuid.uuid4()}", headers=headers)
        assert resp.status_code == 404
    assert len(app_module.job_store._deleted) == before


def test_delete_removes_store_when_s3_cleanup_raises(
    client, app_module, dev_login, monkeypatch
):
    """delete_job_files 抛异常时，store 记录仍必须被移除。"""
    headers, user = _auth_headers(dev_login)
    job_id = f"stage3-cleanup-error-{uuid.uuid4()}"
    _create_job(
        app_module,
        job_id,
        status=COMPLETED,
        progress=100,
        output_file=str(app_module.OUTPUT_FOLDER / job_id / "skills_output.zip"),
        original_s3_key="uploads/user/job/book.pdf",
        user_id=user["id"],
    )

    def boom(keys):
        raise RuntimeError("cleanup boom")

    monkeypatch.setattr(app_module, "delete_job_files", boom)

    resp = client.delete(f"/api/delete/{job_id}", headers=headers)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert app_module.job_store.contains(job_id) is False
    assert app_module.job_store.is_deleted(job_id) is True
    assert client.get(f"/api/status/{job_id}", headers=headers).status_code == 404


def test_quota_rollback_refunds_once_and_is_independent(app_module, db_client, dev_login):
    """收尾补偿：user_skills 删除失败不阻断配额归还，且同一任务只归还一次。

    新语义下配额在上传时原子预占（余额 -1），回滚只负责把这次预占还回去；
    `total_tasks_used` 只在成功终态累加，所以回滚不应改动它。
    """
    _token, user = dev_login()
    user_id = user["id"]
    job_id = f"stage5-rollback-{uuid.uuid4()}"

    assert app_module._consume_quota(db_client, user_id) == 9
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations[job_id] = user_id

    class _BrokenSkills:
        def delete(self):
            return self

        def eq(self, *args):
            return self

        def execute(self):
            raise RuntimeError("user_skills delete failed")

    class _Client:
        def table(self, name):
            return _BrokenSkills()

    # user_skills 删除抛错也不能挡住配额归还
    app_module._rollback_user_skill(_Client(), job_id, user_id, db_saved=True)

    rows = db_client.table("users").select("*").eq("id", user_id).execute().data
    assert rows[0]["remaining_tasks"] == 10
    assert rows[0]["total_tasks_used"] == 0

    # 重复补偿不得再次归还（停止/删除/失败三条路径可能都触发）
    app_module._rollback_user_skill(None, job_id, user_id, db_saved=False)
    rows = db_client.table("users").select("*").eq("id", user_id).execute().data
    assert rows[0]["remaining_tasks"] == 10
    assert rows[0]["total_tasks_used"] == 0
