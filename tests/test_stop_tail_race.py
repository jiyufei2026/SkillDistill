"""停止链「慢收尾」竞态用例（#23 评审缺口）。

覆盖迟到 rollback 留 stopped 行、停止落库两条时序、DB 故障 fail-closed，以及
重启后磁盘恢复 / 孤儿恢复都不得把 stopped 复活成 completed。
"""

import io
import json
import shutil
import threading
import time
import uuid

import pytest


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _cleanup(app_module, db_client, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(app_module.OUTPUT_FOLDER / job_id, ignore_errors=True)
    db_client.table("user_skills").delete().eq("job_id", job_id).execute()


def _seed_orphan(app_module, db_client, job_id, user_id, status):
    """造一个「磁盘有 metadata、DB 有状态行」的孤儿任务。"""
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps({"source": "book.pdf", "total_skills": 2, "user_id": user_id}),
        encoding="utf-8",
    )
    db_client.table("user_skills").insert({
        "user_id": user_id,
        "job_id": job_id,
        "pdf_name": "book.pdf",
        "skills_count": 2 if status == "completed" else 0,
        "status": status,
    }).execute()


def test_stop_timeout_keeps_stopped_row_after_late_rollback(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch
):
    """stop 超时（线程仍在收尾）+ 迟到 rollback：最终行仍是 stopped 且字段清零。"""
    token, user = dev_login()
    headers = _auth(token)
    inserted = threading.Event()
    real_factory = app_module.get_supabase_client

    class _SlowInsert:
        """把工作线程卡在 insert 之后：覆盖 stop 的等待超时窗口。"""

        def __init__(self, builder):
            self._builder = builder

        def execute(self):
            result = self._builder.execute()
            inserted.set()
            time.sleep(1.0)
            return result

    class _UserSkillsTable:
        def __init__(self, table):
            self._table = table

        def insert(self, data):
            return _SlowInsert(self._table.insert(data))

        def __getattr__(self, item):
            return getattr(self._table, item)

    class _Client:
        def __init__(self, client):
            self._client = client

        def table(self, name):
            table = self._client.table(name)
            return _UserSkillsTable(table) if name == "user_skills" else table

        def __getattr__(self, item):
            return getattr(self._client, item)

    def slow_client(**kwargs):
        return _Client(real_factory(**kwargs))

    monkeypatch.setattr(app_module, "get_supabase_client", slow_client)
    monkeypatch.setattr(app_module, "JOB_CANCEL_TIMEOUT", 0.2)

    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(small_pdf), "stop-tail.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        assert inserted.wait(120), "工作线程未走到 user_skills 写入"
        worker = app_module.job_store.get_thread(job_id)
        assert worker is not None

        resp = client.post(f"/api/stop/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.get(job_id)["status"] == "stopped"

        worker.join(60)
        assert worker.is_alive() is False

        rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        assert len(rows) == 1, f"停炉行被收尾补偿删掉了: {rows}"
        row = rows[0]
        assert row["status"] == "stopped"
        assert row["skills_count"] == 0, "stopped 行不得挂 completed 的 skills_count"
        assert row["skills_data"] is None
        assert row["zip_storage_key"] is None
        assert row["metadata_storage_key"] is None
        assert app_module.job_store.get(job_id)["status"] == "stopped"
    finally:
        _cleanup(app_module, db_client, job_id)


def test_persist_stopped_clears_existing_completed_row(app_module, dev_login, db_client):
    """`_persist_stopped_skill` 的 UPDATE 分支：completed 行改 stopped 并清零产物。"""
    _token, user = dev_login()
    user_id = user["id"]
    job_id = f"stop-update-{uuid.uuid4()}"
    db_client.table("user_skills").insert({
        "user_id": user_id,
        "job_id": job_id,
        "pdf_name": "book.pdf",
        "skills_count": 4,
        "skills_data": {"skills": [{"name": "leftover"}]},
        "status": "completed",
        "zip_storage_key": f"skills/{user_id}/{job_id}/output.zip",
        "metadata_storage_key": f"skills/{user_id}/{job_id}/metadata.json",
        "original_file_storage_key": f"uploads/{user_id}/{job_id}/book.pdf",
    }).execute()

    try:
        persisted = app_module._persist_stopped_skill(
            job_id, {"user_id": user_id, "original_filename": "book.pdf"}
        )
        assert persisted is True

        rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        assert len(rows) == 1
        row = rows[0]
        assert row["status"] == "stopped"
        assert row["skills_count"] == 0
        assert row["skills_data"] is None
        assert row["zip_storage_key"] is None, "停止后不得保留 completed 的 zip key"
        assert row["metadata_storage_key"] is None
        assert row["original_file_storage_key"] is None
    finally:
        _cleanup(app_module, db_client, job_id)


def test_orphan_recovery_respects_stopped_row(client, app_module, dev_login, db_client):
    """孤儿恢复读 DB 状态：stopped 行不改写成 completed，也不给 download_url。"""
    _token, user = dev_login()
    stopped_job = f"stop-orphan-{uuid.uuid4()}"
    completed_job = f"stop-orphan-done-{uuid.uuid4()}"
    headers = _auth(_token)
    for job_id, status in ((stopped_job, "stopped"), (completed_job, "completed")):
        _seed_orphan(app_module, db_client, job_id, user["id"], status)

    try:
        payload = client.get(f"/api/status/{stopped_job}", headers=headers).get_json()
        assert payload["status"] == "stopped", "孤儿恢复不得把 stopped 改写成 completed"
        assert "download_url" not in payload, "stopped 任务不得给下载链接"
        assert payload["progress"] == 0 and payload["total_skills"] == 0
        assert not app_module.job_store.get(stopped_job).get("download_url")

        # 对照：completed 孤儿仍按原口径恢复并提供下载链接
        payload = client.get(f"/api/status/{completed_job}", headers=headers).get_json()
        assert payload["status"] == "completed"
        assert payload["download_url"] == f"/download/{completed_job}"
    finally:
        for job_id in (stopped_job, completed_job):
            _cleanup(app_module, db_client, job_id)


def test_disk_restore_keeps_stopped_row_without_download(app_module, dev_login, db_client):
    """启动期磁盘恢复不得把 stopped 复活成可下载的 completed（重启后 /download 200）。"""
    _token, user = dev_login()
    job_id = f"stop-disk-{uuid.uuid4()}"
    _seed_orphan(app_module, db_client, job_id, user["id"], "stopped")
    try:
        app_module.restore_jobs_from_disk(app_module.restore_jobs_from_database())
        job = app_module.job_store.get(job_id)
        assert job is not None and job["status"] == "stopped"
        assert job["progress"] == 0 and job["total_skills"] == 0
        assert "download_url" not in job and "output_file" not in job
    finally:
        _cleanup(app_module, db_client, job_id)


def test_orphan_recovery_fails_closed_when_db_unavailable(
    client, app_module, dev_login, db_client, monkeypatch
):
    """DB 不可用时孤儿不按 completed 落地：503，且不把错误终态缓存进内存。"""
    _token, user = dev_login()
    job_id = f"stop-dbdown-{uuid.uuid4()}"
    _seed_orphan(app_module, db_client, job_id, user["id"], "completed")

    def boom(**kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(app_module, "get_supabase_client", boom)
    try:
        resp = client.get(f"/api/status/{job_id}", headers=_auth(_token))
        assert resp.status_code == 503
        assert app_module.job_store.contains(job_id) is False, "DB 故障不得缓存 completed"
    finally:
        app_module._DB_DOWN_UNTIL[0] = 0.0
        _cleanup(app_module, db_client, job_id)


def test_stop_insert_then_worker_insert_conflict_stays_stopped(
    app_module, dev_login, db_client
):
    """stop 先 INSERT stopped、工作线程 INSERT 撞唯一约束被吞：仍只有 stopped 单行。"""
    _token, user = dev_login()
    job_id = f"stop-conflict-{uuid.uuid4()}"
    assert app_module.job_store.create(job_id, {
        "status": "stopped", "filename": "book.pdf", "user_id": user["id"],
    })
    try:
        assert app_module._persist_stopped_skill(job_id, app_module.job_store.get(job_id))
        dup = {"user_id": user["id"], "job_id": job_id, "pdf_name": "book.pdf",
               "skills_count": 5, "status": "completed"}
        pytest.raises(Exception, lambda: db_client.table("user_skills").insert(dup).execute())
        db_client._session.rollback()  # 本地 SQLite 会话冲突后必须回滚才能继续用

        # 收尾补偿按 stopped 分流：既不删行，也不改回 completed
        app_module._rollback_after_cancel(
            db_client, job_id, user["id"], True, app_module.job_store.get(job_id)
        )
        rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        assert len(rows) == 1 and rows[0]["status"] == "stopped", rows
        assert rows[0]["skills_count"] == 0
    finally:
        _cleanup(app_module, db_client, job_id)
