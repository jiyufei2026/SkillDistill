"""下载链固定顺序与命中层级日志（阶段 4 切片 2）。

覆盖 docs/storage-consistency.md §3.1 的固定顺序：
状态门 → ① DB 记录 → ② 推导 key `skills/{owner}/{job}/output.zip` → ③ 热文件 → 404，
以及每次命中的固定日志字段 `[Download] hit=db|s3|local|none`：

- hit=s3：对象确认存在（DB 记录提供 key，或按布局推导出的 key）；
- hit=local：/tmp 热输出目录里的 ZIP；
- hit=db（带 verified=0）：对象存在性探测不可用（S3 后端 exists=None），
  热文件也不存在时才下发的未验证地址；
- hit=none：四处都没有。

另含契约补充：未知 job → 404，他人 job（存在）→ 403；越界 key 不下发地址；
DB 行归属与已鉴权归属不一致时退回调用者前缀；`_job_exists` 能识别 DB 行。
"""

import logging
import os
import shutil
import uuid
import zipfile
from pathlib import Path

import pytest


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _storage_root():
    return Path(os.environ["LOCAL_DATA_DIR"]) / "storage"


def _new_job_id(prefix):
    return f"dl-{prefix}-{uuid.uuid4()}"


def _write_object(key, content=b"PK\x03\x04 storage zip"):
    """在本地对象存储根目录写一个对象（本地模式下的“S3”）。"""
    path = _storage_root() / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _cleanup_key(key):
    shutil.rmtree((_storage_root() / key).parent, ignore_errors=True)


def _insert_row(app_module, user_id, job_id, zip_storage_key=None, pdf_name="book.pdf"):
    """向 user_skills 插一行已完成记录（本地 SQLite）。"""
    client = app_module.get_supabase_client(use_service_role=True)
    client.table("user_skills").insert({
        "user_id": user_id,
        "job_id": job_id,
        "pdf_name": pdf_name,
        "skills_count": 1,
        "skills_data": {"skills": [{"skill_id": "s1", "name": "Skill", "description": "d"}]},
        "status": "completed",
        "zip_storage_key": zip_storage_key,
    }).execute()
    return client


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
    """造一个已存在的热产物 ZIP，返回路径。"""
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / "skills_output.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("SKILL.md", "# demo skill\n")
    return zip_path


def _cleanup_job(app_module, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(app_module.OUTPUT_FOLDER / job_id, ignore_errors=True)


def test_download_hits_db_record(client, app_module, dev_login, caplog):
    """DB 行 + 对象存在：按 DB 的 zip_storage_key 命中对象存储，日志 hit=s3。"""
    token, user = dev_login()
    job_id = _new_job_id("db")
    key = f"skills/{user['id']}/{job_id}/output.zip"
    _write_object(key)
    _insert_row(app_module, user["id"], job_id, zip_storage_key=key)
    # 无 output_file、无热产物：命中只可能来自 DB 记录这一层
    _create_job(app_module, job_id, user["id"])
    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert body["download_url"].endswith(f"/api/local-download/{key}")
        assert body["filename"] == "book_skills.zip"

        download_lines = [line for line in caplog.text.splitlines() if "[Download]" in line]
        assert any("hit=s3" in line and "from=db" in line for line in download_lines)
        # S1/BL2：全量日志（含存储层）都不得回显完整 user_id（含手机号形态）
        assert user["id"] not in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)
        _cleanup_key(key)


def test_download_falls_back_to_derived_key(client, app_module, dev_login, caplog):
    """DB 行缺失但推导 key 的对象存在：仍然下载成功，日志 hit=s3 from=derived。"""
    token, user = dev_login()
    job_id = _new_job_id("derived")
    key = f"skills/{user['id']}/{job_id}/output.zip"
    _write_object(key)
    _create_job(app_module, job_id, user["id"])
    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert body["download_url"].endswith(f"/api/local-download/{key}")
        assert caplog.text.count("hit=s3") == 1

        download_lines = [line for line in caplog.text.splitlines() if "[Download]" in line]
        assert any("from=derived" in line for line in download_lines)
        # 存储层的 `Generated local download URL` 等日志同样不得带完整 user_id
        assert user["id"] not in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)
        _cleanup_key(key)


@pytest.mark.parametrize("exists_result", [None, False])
def test_download_falls_back_to_hot_file(
    client, app_module, dev_login, caplog, monkeypatch, exists_result
):
    """对象探测返回 None/False 时继续走本层：热文件存在则 hit=local。"""
    token, user = dev_login()
    job_id = _new_job_id("hot")
    key = f"skills/{user['id']}/{job_id}/output.zip"
    _write_object(key)
    _insert_row(app_module, user["id"], job_id, zip_storage_key=key)
    output_file = _make_hot_zip(app_module, job_id)
    _create_job(app_module, job_id, user["id"], output_file=str(output_file))

    monkeypatch.setattr(app_module, "storage_object_exists", lambda _key: exists_result)
    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert "application/zip" in resp.headers["Content-Type"]
        assert resp.data.startswith(b"PK")
        assert f"[Download] hit=local job={job_id}" in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)
        _cleanup_key(key)


def test_download_miss_returns_404_and_logs(client, app_module, dev_login, caplog):
    """DB 行、对象、热文件都没有：404，日志 hit=none 且带 tried 清单。"""
    token, user = dev_login()
    job_id = _new_job_id("miss")
    _create_job(app_module, job_id, user["id"])
    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 404
        assert resp.get_json()["error"] == "Output file not found"

        assert f"[Download] hit=none job={job_id}" in caplog.text
        assert "tried=db,s3,local" in caplog.text
        assert "db_miss" in caplog.text
    finally:
        _cleanup_job(app_module, job_id)


def test_download_rejects_unfinished_job_before_storage(
    client, app_module, dev_login, monkeypatch
):
    """未完成状态在存储访问之前就被拦下：400，且存储函数一次都没被调用。"""
    token, user = dev_login()
    job_id = _new_job_id("unfinished")
    _create_job(app_module, job_id, user["id"], status="processing", progress=10)

    def _boom(*args, **kwargs):
        raise AssertionError("未完成状态下不应访问存储")

    monkeypatch.setattr(app_module, "storage_object_exists", _boom)
    monkeypatch.setattr(app_module, "generate_download_url", _boom)
    try:
        resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Processing not completed"
    finally:
        _cleanup_job(app_module, job_id)


def test_download_unknown_job_returns_404(client, dev_login):
    """未知 job（无 DB 行、无 metadata、无产物）：404 Job not found，而非 403。"""
    token, _user = dev_login()
    unknown = f"dl-unknown-{uuid.uuid4()}"

    resp = client.get(f"/download/{unknown}", headers=_auth(token))
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "Job not found"

    resp = client.get(f"/api/metadata/{unknown}", headers=_auth(token))
    assert resp.status_code == 404

    # 未认证仍优先 401，不因未知 id 变成 404
    assert client.get(f"/download/{unknown}").status_code == 401


def test_download_other_users_job_is_403(client, app_module, dev_login):
    """任务存在但不属于当前用户：仍然是 403，与未知 job 的 404 区分开。"""
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = _new_job_id("other")
    _create_job(app_module, job_id, user_a["id"])
    try:
        assert client.get(f"/download/{job_id}", headers=_auth(token_b)).status_code == 403
        assert client.get(f"/api/metadata/{job_id}", headers=_auth(token_b)).status_code == 403
    finally:
        _cleanup_job(app_module, job_id)


def test_download_serves_unverified_record_without_hot_file(
    client, app_module, dev_login, caplog, monkeypatch
):
    """exists=None 且无热文件：下发未验证地址，日志 hit=db 且带 verified=0。"""
    token, user = dev_login()
    job_id = _new_job_id("unverified")
    key = f"skills/{user['id']}/{job_id}/output.zip"
    _write_object(key)
    _insert_row(app_module, user["id"], job_id, zip_storage_key=key)
    _create_job(app_module, job_id, user["id"])  # 无 output_file、无热产物

    monkeypatch.setattr(app_module, "storage_object_exists", lambda _key: None)
    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert body["download_url"].endswith(f"/api/local-download/{key}")

        assert f"[Download] hit=db job={job_id}" in caplog.text
        assert "verified=0" in caplog.text
        assert "hit=s3" not in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)
        _cleanup_key(key)


def test_download_rejects_out_of_root_record_key(
    client, app_module, dev_login, caplog
):
    """越界 key 必须判为不存在：不下发地址、不出现 hit=db、日志不回显路径。"""
    token, user = dev_login()
    job_id = _new_job_id("escape")
    _insert_row(app_module, user["id"], job_id, zip_storage_key="../../../etc/passwd")
    _create_job(app_module, job_id, user["id"])
    try:
        # B1 的直接契约：越界 key 是「明确不存在」，不能报 None（=存在性未知）
        assert app_module.storage_object_exists("../../../etc/passwd") is False

        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token))

        assert resp.status_code == 404
        body = resp.get_json()
        assert body["error"] == "Output file not found"
        assert "download_url" not in body

        assert f"[Download] hit=none job={job_id}" in caplog.text
        assert "hit=db" not in caplog.text
        assert "passwd" not in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)


def test_download_rejects_record_key_from_other_prefix(
    client, app_module, dev_login, caplog
):
    """行归属正确但 key 指向他人前缀：丢弃该 key，只按调用者前缀推导。"""
    token_a, user_a = dev_login()
    _token_b, user_b = dev_login()
    job_id = _new_job_id("keyprefix")
    object_b = f"skills/{user_b['id']}/{job_id}/output.zip"
    object_a = f"skills/{user_a['id']}/{job_id}/output.zip"
    _write_object(object_b)
    _write_object(object_a)
    # 行归属写 A（与鉴权一致），只有 key 指向 B：仅比对 user_id 发现不了
    _insert_row(app_module, user_a["id"], job_id, zip_storage_key=object_b)
    _create_job(app_module, job_id, user_a["id"])
    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token_a))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        download_url = resp.get_json()["download_url"]
        assert f"/skills/{user_a['id']}/" in download_url
        assert user_b["id"] not in download_url

        assert "reason=key_prefix" in caplog.text
        assert "from=db" not in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)
        _cleanup_key(object_a)
        _cleanup_key(object_b)


def test_download_admin_keeps_db_key_despite_dirty_store(
    client, app_module, dev_login, app_env, caplog
):
    """管理员运维导出：脏内存记录不触发归属纠正，仍按 DB 记录取物。"""
    admin_token, admin_user = dev_login()
    _token_a, user_a = dev_login()
    _token_b, user_b = dev_login()
    # 登录之后再提升管理员，避免其他账号一起变成管理员
    app_env(ADMIN_PHONES=admin_user["phone"])

    job_id = _new_job_id("admin")
    object_b = f"skills/{user_b['id']}/{job_id}/output.zip"
    _write_object(object_b)
    _insert_row(app_module, user_b["id"], job_id, zip_storage_key=object_b)
    _create_job(app_module, job_id, user_a["id"])  # 脏：内存归属与 DB 不一致
    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(admin_token))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert f"/skills/{user_b['id']}/" in resp.get_json()["download_url"]
        assert "owner_mismatch" not in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)
        _cleanup_key(object_b)


def test_download_owner_mismatch_uses_caller_prefix(
    client, app_module, dev_login, caplog
):
    """DB 行指向他人前缀时丢弃该 key：响应只能落在调用者自己的前缀下。"""
    token_a, user_a = dev_login()
    _token_b, user_b = dev_login()
    job_id = _new_job_id("mismatch")
    object_b = f"skills/{user_b['id']}/{job_id}/output.zip"
    object_a = f"skills/{user_a['id']}/{job_id}/output.zip"
    _write_object(object_b)
    _write_object(object_a)
    # 内存记录归属 A，DB 行却写 B + B 的 key
    _insert_row(app_module, user_b["id"], job_id, zip_storage_key=object_b)
    _create_job(app_module, job_id, user_a["id"])
    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.get(f"/download/{job_id}", headers=_auth(token_a))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        download_url = resp.get_json()["download_url"]
        assert f"/skills/{user_a['id']}/" in download_url
        assert user_b["id"] not in download_url

        assert f"[Download] owner_mismatch job={job_id}" in caplog.text
        assert "hit=s3" in caplog.text and "from=derived" in caplog.text
    finally:
        _cleanup_job(app_module, job_id)
        _delete_row(app_module, job_id)
        _cleanup_key(object_a)
        _cleanup_key(object_b)


def test_job_exists_sees_db_row(app_module):
    """`_job_exists` 的 DB 行来源：无内存记录、无热产物时也能判定存在。"""
    job_id = _new_job_id("exists")
    _insert_row(app_module, "user-exists-check", job_id, zip_storage_key=None)
    try:
        assert app_module.job_store.contains(job_id) is False
        assert app_module._job_exists(job_id) is True
    finally:
        _delete_row(app_module, job_id)
    assert app_module._job_exists(job_id) is False


def test_download_rejects_invalid_job_id_after_auth(
    client, dev_login, app_env, caplog
):
    """非法 job_id 段在鉴权之后被拒：不抢 401 优先级，管理员路径也挡住目录探测。"""
    admin_token, admin_user = dev_login()
    app_env(ADMIN_PHONES=admin_user["phone"])

    # 未认证优先 401，不因非法 id 变成 404
    assert client.get("/download/%252e%252e").status_code == 401

    for raw in ("%252e%252e", "a" * 200):
        resp = client.get(f"/download/{raw}", headers=_auth(admin_token))
        assert resp.status_code == 404
        # 管理员不做归属校验：只有 guard 会返回 Job not found，删掉 guard 会落到
        # 热文件探测并返回 Output file not found，本断言即为该守卫的变异检查
        assert resp.get_json()["error"] == "Job not found"
