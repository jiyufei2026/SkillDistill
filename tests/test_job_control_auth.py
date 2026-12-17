"""任务控制路由（stop / delete）的鉴权与归属校验用例。

约定：
- 无 token / 无效 token → 401；
- 任务不存在、或不属于当前用户且非管理员 → 404（与不存在同响应，不泄露存在性）；
- 本人或管理员维持原有成功语义（stop 200/400，delete 200/404）。
"""

import shutil
import uuid


def _create_job(app_module, job_id, user_id, status="processing"):
    """创建一个带输出目录的处理中任务。"""
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "skills_output.zip").write_bytes(b"PK\x03\x04 partial")
    assert app_module.job_store.create(job_id, {
        "status": status,
        "filename": "book.pdf",
        "progress": 10,
        "current_step": "处理中",
        "user_id": user_id,
    })
    return output_dir


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _cleanup(app_module, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(app_module.OUTPUT_FOLDER / job_id, ignore_errors=True)


# ---------------------------------------------------------------------------
# POST /api/stop/<job_id>
# ---------------------------------------------------------------------------

def test_stop_requires_token(client, app_module, dev_login):
    _token, user = dev_login()
    job_id = f"ctl-stop-401-{uuid.uuid4()}"
    _create_job(app_module, job_id, user["id"])
    try:
        assert client.post(f"/api/stop/{job_id}").status_code == 401
        assert client.post(
            f"/api/stop/{job_id}", headers=_headers("not-a-real-token")
        ).status_code == 401
        # 未鉴权不得改动任务
        assert app_module.job_store.get(job_id)["status"] == "processing"
    finally:
        _cleanup(app_module, job_id)


def test_stop_unknown_job_returns_404(client, dev_login):
    token, _user = dev_login()
    resp = client.post(f"/api/stop/ctl-stop-unknown-{uuid.uuid4()}", headers=_headers(token))
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "Job not found"}


def test_stop_rejects_other_user(client, app_module, dev_login):
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = f"ctl-stop-other-{uuid.uuid4()}"
    _create_job(app_module, job_id, user_a["id"])
    try:
        resp = client.post(f"/api/stop/{job_id}", headers=_headers(token_b))
        assert resp.status_code == 404
        assert app_module.job_store.get(job_id)["status"] == "processing"
    finally:
        _cleanup(app_module, job_id)


def test_stop_allows_owner(client, app_module, dev_login):
    token, user = dev_login()
    job_id = f"ctl-stop-owner-{uuid.uuid4()}"
    _create_job(app_module, job_id, user["id"])
    try:
        resp = client.post(f"/api/stop/{job_id}", headers=_headers(token))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["success"] is True
        assert app_module.job_store.get(job_id)["status"] == "stopped"
    finally:
        _cleanup(app_module, job_id)


# ---------------------------------------------------------------------------
# DELETE /api/delete/<job_id>
# ---------------------------------------------------------------------------

def test_delete_requires_token(client, app_module, dev_login):
    _token, user = dev_login()
    job_id = f"ctl-del-401-{uuid.uuid4()}"
    output_dir = _create_job(app_module, job_id, user["id"])
    try:
        assert client.delete(f"/api/delete/{job_id}").status_code == 401
        assert client.delete(
            f"/api/delete/{job_id}", headers=_headers("not-a-real-token")
        ).status_code == 401
        # 未鉴权不得删除任务、目录或留下墓碑
        assert app_module.job_store.contains(job_id) is True
        assert app_module.job_store.is_deleted(job_id) is False
        assert output_dir.exists()
    finally:
        _cleanup(app_module, job_id)


def test_delete_unknown_job_returns_404(client, app_module, dev_login):
    token, _user = dev_login()
    job_id = f"ctl-del-unknown-{uuid.uuid4()}"
    resp = client.delete(f"/api/delete/{job_id}", headers=_headers(token))
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "Job not found"}
    assert app_module.job_store.is_deleted(job_id) is False


def test_delete_rejects_other_user(client, app_module, dev_login):
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = f"ctl-del-other-{uuid.uuid4()}"
    output_dir = _create_job(app_module, job_id, user_a["id"])
    try:
        resp = client.delete(f"/api/delete/{job_id}", headers=_headers(token_b))
        assert resp.status_code == 404
        assert app_module.job_store.contains(job_id) is True
        assert app_module.job_store.is_deleted(job_id) is False
        assert output_dir.exists(), "他人任务的文件不能被删除"
    finally:
        _cleanup(app_module, job_id)


def test_delete_allows_owner(client, app_module, dev_login):
    token, user = dev_login()
    job_id = f"ctl-del-owner-{uuid.uuid4()}"
    output_dir = _create_job(app_module, job_id, user["id"])
    resp = client.delete(f"/api/delete/{job_id}", headers=_headers(token))
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["job_id"] == job_id
    assert app_module.job_store.contains(job_id) is False
    assert not output_dir.exists()


# ---------------------------------------------------------------------------
# 管理员与跨用户
# ---------------------------------------------------------------------------

def test_admin_can_control_other_users_job(
    client, app_module, dev_login, app_env, phone_factory
):
    _token_owner, owner = dev_login()
    admin_phone = phone_factory()
    app_env(ADMIN_PHONES=admin_phone)
    admin_token, _admin = dev_login(phone=admin_phone)

    job_id = f"ctl-admin-{uuid.uuid4()}"
    output_dir = _create_job(app_module, job_id, owner["id"])
    try:
        resp = client.post(f"/api/stop/{job_id}", headers=_headers(admin_token))
        assert resp.status_code == 200, resp.get_data(as_text=True)

        resp = client.delete(f"/api/delete/{job_id}", headers=_headers(admin_token))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.contains(job_id) is False
        assert not output_dir.exists()
    finally:
        _cleanup(app_module, job_id)


def test_cross_user_control_leaves_owner_job_untouched(client, app_module, dev_login):
    """A 的任务：B 调 stop / delete 均 404，且 A 的任务状态与文件保持原样。"""
    token_a, user_a = dev_login()
    token_b, _user_b = dev_login()

    job_id = f"ctl-cross-{uuid.uuid4()}"
    output_dir = _create_job(app_module, job_id, user_a["id"])
    try:
        assert client.post(f"/api/stop/{job_id}", headers=_headers(token_b)).status_code == 404
        assert client.delete(f"/api/delete/{job_id}", headers=_headers(token_b)).status_code == 404

        job = app_module.job_store.get(job_id)
        assert job is not None, "他人任务不能被删除"
        assert job["status"] == "processing"
        assert job["filename"] == "book.pdf"
        assert job["user_id"] == user_a["id"]
        assert app_module.job_store.is_deleted(job_id) is False
        assert output_dir.exists()

        # A 本人仍然可以正常停止并删除
        assert client.post(f"/api/stop/{job_id}", headers=_headers(token_a)).status_code == 200
        assert client.delete(
            f"/api/delete/{job_id}", headers=_headers(token_a)
        ).status_code == 200
        assert app_module.job_store.contains(job_id) is False
    finally:
        _cleanup(app_module, job_id)
