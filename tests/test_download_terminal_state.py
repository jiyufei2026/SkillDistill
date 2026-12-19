"""下载侧终态一致性（阶段 4 切片 4）。

`/download` 的状态门不再只看内存 job：`user_skills.status` 是终态权威。

- completed：放行，继续走 DB key → 推导 key → 热文件；
- stopped：410，任何存储访问都不发生（产物已随停止回滚）；
- DB 不可用：503，不降级到内存状态或热文件；
- DB 行非 completed 时，内存里的 completed 不足以放行（状态以 DB 为准）；
- stopped 只要出现在 DB 行或内存任一侧就按 stopped 处理（停止写库失败时不放行）。
"""

import shutil
import uuid
import zipfile
from pathlib import Path


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _new_job_id(prefix):
    return f"ts-{prefix}-{uuid.uuid4()}"


def _insert_row(app_module, user_id, job_id, status, zip_storage_key=None,
                pdf_name="book.pdf"):
    """向 user_skills 插一行指定状态的记录（本地 SQLite）。"""
    app_module.get_supabase_client(use_service_role=True).table("user_skills").insert({
        "user_id": user_id,
        "job_id": job_id,
        "pdf_name": pdf_name,
        "skills_count": 0,
        "skills_data": None,
        "status": status,
        "zip_storage_key": zip_storage_key,
    }).execute()


def _delete_row(app_module, job_id):
    app_module.get_supabase_client(use_service_role=True).table(
        "user_skills"
    ).delete().eq("job_id", job_id).execute()


def _create_job(app_module, job_id, user_id, status="completed", **extra):
    data = {
        "status": status,
        "filename": "book.pdf",
        "progress": 100,
        "current_step": "完成",
        "user_id": user_id,
    }
    data.update(extra)
    assert app_module.job_store.create(job_id, data), f"任务创建失败: {job_id}"


def _make_hot_zip(app_module, job_id):
    """造一个热产物 ZIP：用来验证「即使热文件存在也不能绕过状态门」。"""
    output_dir = Path(app_module.OUTPUT_FOLDER) / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / "skills_output.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("SKILL.md", "# demo skill\n")
    return zip_path


def _cleanup_job(app_module, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(Path(app_module.OUTPUT_FOLDER) / job_id, ignore_errors=True)


def _forbid_storage(monkeypatch, app_module):
    """状态门未通过时不允许碰存储：任何调用都让用例失败。"""

    def _boom(*args, **kwargs):
        raise AssertionError("状态门未通过时不应访问存储")

    monkeypatch.setattr(app_module, "storage_object_exists", _boom)
    monkeypatch.setattr(app_module, "generate_download_url", _boom)


def test_completed_row_allows_hot_file(client, app_module, dev_login):
    """completed 行放行：无存储 key 时照旧回退热文件，响应仍是 ZIP 流。"""
    token, user = dev_login()
    job_id = _new_job_id("ok")
    _insert_row(app_module, user["id"], job_id, status="completed")
    output_file = _make_hot_zip(app_module, job_id)
    _create_job(app_module, job_id, user["id"], output_file=str(output_file))
    try:
        resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.data.startswith(b"PK")
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)


def test_stopped_db_row_returns_410_without_storage_access(
    client, app_module, dev_login, caplog, monkeypatch
):
    """DB 行 stopped：410，且热文件/对象 key 都不能把它变成可下载。"""
    token, user = dev_login()
    job_id = _new_job_id("stopped")
    key = f"skills/{user['id']}/{job_id}/output.zip"
    _insert_row(app_module, user["id"], job_id, status="stopped",
                zip_storage_key=key)
    output_file = _make_hot_zip(app_module, job_id)
    _create_job(app_module, job_id, user["id"], output_file=str(output_file))
    _forbid_storage(monkeypatch, app_module)
    try:
        with caplog.at_level("INFO", logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 410
        assert resp.get_json()["error"] == "Job was stopped"
        assert f"[Download] status=stopped job={job_id}" in caplog.text
        assert "hit=s3" not in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)


def test_stopped_memory_beats_completed_row(
    client, app_module, dev_login, monkeypatch
):
    """落库 stopped 失败时（DB 行仍是 completed）：内存 stopped 仍须拦住。"""
    token, user = dev_login()
    job_id = _new_job_id("race")
    key = f"skills/{user['id']}/{job_id}/output.zip"
    _insert_row(app_module, user["id"], job_id, status="completed",
                zip_storage_key=key)
    _create_job(app_module, job_id, user["id"], status="stopped", progress=0)
    _forbid_storage(monkeypatch, app_module)
    try:
        resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 410
        assert resp.get_json()["error"] == "Job was stopped"
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)


def test_non_completed_db_row_blocks_completed_memory(
    client, app_module, dev_login, caplog, monkeypatch
):
    """DB 行 processing + 内存 completed：以 DB 为准，400 且不访问存储。"""
    token, user = dev_login()
    job_id = _new_job_id("processing")
    output_file = _make_hot_zip(app_module, job_id)
    _insert_row(app_module, user["id"], job_id, status="processing")
    _create_job(app_module, job_id, user["id"], output_file=str(output_file))
    _forbid_storage(monkeypatch, app_module)
    try:
        with caplog.at_level("INFO", logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Processing not completed"
        assert f"[Download] not_completed job={job_id} status=processing" in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)


def test_db_unavailable_returns_503_without_fallback(
    client, app_module, dev_login, caplog, monkeypatch
):
    """DB 不可用：503，不拿内存 completed 或热文件降级放行。"""
    token, user = dev_login()
    job_id = _new_job_id("dbdown")
    output_file = _make_hot_zip(app_module, job_id)
    _create_job(app_module, job_id, user["id"], output_file=str(output_file))

    def _boom(**kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(app_module, "get_supabase_client", _boom)
    try:
        with caplog.at_level("INFO", logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 503
        assert resp.get_json()["error"] == "Storage state unavailable"
        # 不得把热文件当兜底：响应必须是 JSON，不是 ZIP 流
        assert not resp.data.startswith(b"PK")
        assert f"[Download] db_unavailable job={job_id}" in caplog.text
    finally:
        monkeypatch.undo()
        _cleanup_job(app_module, job_id)
