"""阶段 2 鉴权矩阵：/api/status、结果类路由管理员放行、verify-code 生产分支、/api/jobs 隔离。

与既有用例的分工：
- `test_result_routes_auth.py` 覆盖结果类四路由的 401/403/本人 200，这里只补「管理员放行」
  这个此前没有用例的空档。
- `test_job_control_auth.py` 覆盖 stop/delete 的 401/404 与管理员；这里不重复。
- `/api/status/<job_id>` 已于 S2-B 加上归属校验：未带 token / token 无效 401，他人任务
  与不存在任务返回完全相同的 404，本人 200，管理员放行。归属按「内存 → DB 行 →
  磁盘 metadata」三级解析（服务重启后的孤儿任务也认主），DB 不可用回 503。
- verify-code 生产分支（过期 / 3 次上限 / 一次性消费）此前无覆盖：走真实的发码→校验
  流程，只把短信发送函数换成桩，不直接改内部字典。
"""

import json
import os
import shutil
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _create_processing_job(app_module, job_id, user_id):
    assert app_module.job_store.create(job_id, {
        "status": "processing",
        "filename": "book.pdf",
        "progress": 10,
        "current_step": "处理中",
        "user_id": user_id,
    })
    return job_id


def _make_completed_job(app_module, user_id, job_id):
    """造一个已完成任务：输出目录（metadata.json / SKILL.md / ZIP）+ 内存任务记录。"""
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps({"source": "book.pdf", "total_skills": 1, "skills": ["demo-skill"]}),
        encoding="utf-8",
    )
    (output_dir / "SKILL.md").write_text("# demo skill\n", encoding="utf-8")
    zip_path = output_dir / "skills_output.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("SKILL.md", "# demo skill\n")

    assert app_module.job_store.create(job_id, {
        "status": "completed",
        "filename": "book.pdf",
        "progress": 100,
        "current_step": "处理完成",
        "output_file": str(zip_path),
        "user_id": user_id,
        "total_skills": 1,
    })
    return output_dir


def _cleanup_job(app_module, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(app_module.OUTPUT_FOLDER / job_id, ignore_errors=True)


def _local_storage_key(user_id, job_id, name="book.pdf"):
    """在本地存储根下写一个文件，返回可下载的相对 key。"""
    root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    path = root / "uploads" / user_id / job_id / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"PK\x03\x04 local zip")
    return f"uploads/{user_id}/{job_id}/{name}"


def _cleanup_local(user_id, job_id):
    root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    shutil.rmtree(root / "uploads" / user_id / job_id, ignore_errors=True)


# ---------------------------------------------------------------------------
# /api/status/<job_id> 鉴权矩阵
# ---------------------------------------------------------------------------

def test_status_requires_token(client, app_module, dev_login):
    """未带 token / token 无效都必须 401，且不能返回任务内容。"""
    _token, user = dev_login()
    job_id = _create_processing_job(app_module, f"s2-status-401-{uuid.uuid4()}", user["id"])
    try:
        resp = client.get(f"/api/status/{job_id}")
        assert resp.status_code == 401
        assert "book.pdf" not in resp.get_data(as_text=True)

        resp = client.get(f"/api/status/{job_id}", headers=_headers("not-a-real-token"))
        assert resp.status_code == 401
        assert "book.pdf" not in resp.get_data(as_text=True)
    finally:
        _cleanup_job(app_module, job_id)


def test_status_rejects_other_user(client, app_module, dev_login):
    """他人任务返回 404（与不存在同响应），且响应里不得出现任务内容。"""
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = _create_processing_job(app_module, f"s2-status-403-{uuid.uuid4()}", user_a["id"])
    try:
        resp = client.get(f"/api/status/{job_id}", headers=_headers(token_b))
        assert resp.status_code == 404
        assert "book.pdf" not in resp.get_data(as_text=True)
    finally:
        _cleanup_job(app_module, job_id)


def test_status_other_job_matches_unknown_job(client, app_module, dev_login):
    """他人任务与不存在任务必须逐字节一致：状态码、响应体都不能有差别。"""
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = _create_processing_job(app_module, f"s2-status-same-{uuid.uuid4()}", user_a["id"])
    missing_id = f"s2-status-missing-{uuid.uuid4()}"
    try:
        other = client.get(f"/api/status/{job_id}", headers=_headers(token_b))
        missing = client.get(f"/api/status/{missing_id}", headers=_headers(token_b))

        assert other.status_code == missing.status_code == 404
        assert other.get_data() == missing.get_data(), "他人任务与不存在任务的响应体不一致"
        assert other.get_json() == {"error": "Job not found"}
    finally:
        _cleanup_job(app_module, job_id)


def test_status_unknown_job_returns_404(client, dev_login):
    """已登录用户查不存在的任务返回 404（与「他人任务」同响应，见上一条）。"""
    token, _user = dev_login()

    resp = client.get(
        f"/api/status/s2-status-unknown-{uuid.uuid4()}", headers=_headers(token)
    )

    assert resp.status_code == 404
    assert resp.get_json() == {"error": "Job not found"}


def test_status_allows_owner(client, app_module, dev_login):
    """本人查询返回 200，且字段保持既有契约。"""
    token, user = dev_login()
    job_id = _create_processing_job(app_module, f"s2-status-owner-{uuid.uuid4()}", user["id"])
    try:
        resp = client.get(f"/api/status/{job_id}", headers=_headers(token))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert body["job_id"] == job_id
        assert body["status"] == "processing"
        assert body["filename"] == "book.pdf"
        assert body["original_filename"] == "book.pdf"
    finally:
        _cleanup_job(app_module, job_id)


def test_status_allows_admin(client, app_module, dev_login, app_env, phone_factory):
    """管理员可查看他人任务状态（与结果类路由的管理员放行同口径）。"""
    _owner_token, owner = dev_login()
    admin_phone = phone_factory()
    app_env(ADMIN_PHONES=admin_phone)
    admin_token, _admin = dev_login(phone=admin_phone)

    job_id = _create_processing_job(app_module, f"s2-status-admin-{uuid.uuid4()}", owner["id"])
    try:
        resp = client.get(f"/api/status/{job_id}", headers=_headers(admin_token))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["filename"] == "book.pdf"
    finally:
        _cleanup_job(app_module, job_id)


def test_status_admin_can_read_orphan_without_owner(
    client, app_module, dev_login, app_env, phone_factory
):
    """无归属（legacy）孤儿任务：非管理员 404 且不触发恢复，管理员 200。

    归属解析到不了 owner 时，只有管理员能看；非管理员拿到的仍是「不存在」同响应。
    """
    admin_phone = phone_factory()
    app_env(ADMIN_PHONES=admin_phone)
    admin_token, _admin = dev_login(phone=admin_phone)
    job_id = f"s2-status-legacy-{uuid.uuid4()}"
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps({"source": "book.pdf", "total_skills": 1}), encoding="utf-8"
    )
    try:
        owner_token, _owner = dev_login()
        resp = client.get(f"/api/status/{job_id}", headers=_headers(owner_token))
        assert resp.status_code == 404
        assert app_module.job_store.contains(job_id) is False, "非管理员不得触发孤儿恢复"

        resp = client.get(f"/api/status/{job_id}", headers=_headers(admin_token))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert body["status"] == "completed"
        assert body["filename"] == "book.pdf"
    finally:
        _cleanup_job(app_module, job_id)


def test_status_db_owner_overrides_metadata(client, app_module, dev_login, db_client):
    """DB 行 owner=B、metadata owner=A：按 DB 判权（A 404、B 200），不是 metadata 优先。"""
    token_a, user_a = dev_login()
    token_b, user_b = dev_login()
    job_id = f"s2-status-priority-{uuid.uuid4()}"
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps({"source": "book.pdf", "total_skills": 1, "user_id": user_a["id"]}),
        encoding="utf-8",
    )
    db_client.table("user_skills").insert({
        "user_id": user_b["id"],
        "job_id": job_id,
        "pdf_name": "book.pdf",
        "skills_count": 1,
        "status": "completed",
    }).execute()
    try:
        resp = client.get(f"/api/status/{job_id}", headers=_headers(token_a))
        assert resp.status_code == 404, "metadata 里写着 A，但 DB 行权威，A 不该放行"

        resp = client.get(f"/api/status/{job_id}", headers=_headers(token_b))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["status"] == "completed"
        assert app_module.job_store.get(job_id)["user_id"] == user_b["id"]
    finally:
        _cleanup_job(app_module, job_id)
        db_client.table("user_skills").delete().eq("job_id", job_id).execute()


# ---------------------------------------------------------------------------
# 结果类路由：管理员放行（本人/他人已在 test_result_routes_auth.py 覆盖）
# ---------------------------------------------------------------------------
@pytest.fixture
def admin_token(app_env, phone_factory, dev_login):
    """配置 ADMIN_PHONES 并以该号码登录，返回 (token, user)。"""
    phone = phone_factory()
    app_env(ADMIN_PHONES=phone)
    return dev_login(phone=phone)


def test_download_allows_admin(client, app_module, dev_login, admin_token):
    _owner_token, owner = dev_login()
    admin, _admin_user = admin_token
    job_id = f"s2-adm-dl-{uuid.uuid4()}"
    _make_completed_job(app_module, owner["id"], job_id)
    try:
        resp = client.get(f"/download/{job_id}", headers=_headers(admin))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.data.startswith(b"PK"), "下载内容不是 ZIP"
    finally:
        _cleanup_job(app_module, job_id)


def test_metadata_allows_admin(client, app_module, dev_login, admin_token):
    _owner_token, owner = dev_login()
    admin, _admin_user = admin_token
    job_id = f"s2-adm-meta-{uuid.uuid4()}"
    _make_completed_job(app_module, owner["id"], job_id)
    try:
        resp = client.get(f"/api/metadata/{job_id}", headers=_headers(admin))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["total_skills"] == 1
    finally:
        _cleanup_job(app_module, job_id)


def test_skill_file_allows_admin(client, app_module, dev_login, admin_token):
    _owner_token, owner = dev_login()
    admin, _admin_user = admin_token
    job_id = f"s2-adm-skill-{uuid.uuid4()}"
    _make_completed_job(app_module, owner["id"], job_id)
    try:
        resp = client.get(f"/api/skill/{job_id}/SKILL.md", headers=_headers(admin))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert "demo skill" in resp.get_data(as_text=True)
    finally:
        _cleanup_job(app_module, job_id)


def test_local_download_allows_admin(client, dev_login, admin_token):
    _owner_token, owner = dev_login()
    admin, _admin_user = admin_token
    job_id = f"s2-adm-local-{uuid.uuid4()}"
    key = _local_storage_key(owner["id"], job_id)
    try:
        resp = client.get(f"/api/local-download/{key}", headers=_headers(admin))

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.data.startswith(b"PK")
    finally:
        _cleanup_local(owner["id"], job_id)


# ---------------------------------------------------------------------------
# verify-code 生产分支：过期 / 3 次上限 / 一次性消费
# ---------------------------------------------------------------------------

@pytest.fixture
def production_sms(app_module, monkeypatch):
    """生产分支发码：只替换短信发送，其余（生成、存储、频控）走真实实现。

    返回已发送记录的列表，元素为 (phone, code)。
    """
    monkeypatch.setattr(app_module, "ALIYUN_ACCESS_KEY_ID", "test-key")
    monkeypatch.setattr(app_module, "ALIYUN_ACCESS_KEY_SECRET", "test-secret")
    monkeypatch.setattr(app_module, "ALIYUN_SMS_SIGN_NAME", "test-sign")
    monkeypatch.setattr(app_module, "ALIYUN_SMS_TEMPLATE_CODE", "test-template")

    sent = []

    def fake_send(phone_number, code):
        sent.append((phone_number, code))
        return {"success": True, "request_id": "stub"}

    monkeypatch.setattr(app_module, "send_aliyun_sms", fake_send)
    return sent


def _send_code_and_get(client, phone, sent):
    """走真实 send-code 拿到验证码。"""
    resp = client.post("/api/auth/send-code", json={"phone": phone})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert sent, "生产分支必须调用短信发送"
    return sent[-1][1]


def test_verify_code_expired_rejected(
    client, app_module, app_env, phone_factory, production_sms
):
    app_env(DEV_MODE="false")
    phone = phone_factory()
    code = _send_code_and_get(client, phone, production_sms)

    storage_key = f"+86{phone}"
    assert storage_key in app_module.verification_codes
    # 只有把时钟推过过期点才能覆盖这条分支，其他路径都无法构造过期验证码
    app_module.verification_codes[storage_key]["expiry"] = datetime.now() - timedelta(seconds=1)

    resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": code})

    assert resp.status_code == 401
    assert resp.get_json()["code"] == "EXPIRED"
    assert storage_key not in app_module.verification_codes, "过期验证码必须被清理"


def test_verify_code_locks_after_three_failures(
    client, app_module, app_env, phone_factory, production_sms
):
    app_env(DEV_MODE="false")
    phone = phone_factory()
    code = _send_code_and_get(client, phone, production_sms)
    wrong = "000000" if code != "000000" else "111111"

    for expected_left in (2, 1, 0):
        resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": wrong})
        body = resp.get_json()
        assert resp.status_code == 401, body
        assert body["code"] == "INVALID_CODE"
        assert body["attempts_left"] == expected_left

    # 第 4 次即使给的是正确验证码也必须拒绝：次数上限先于比对
    resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": code})

    assert resp.status_code == 401
    assert resp.get_json()["code"] == "TOO_MANY_ATTEMPTS"
    assert f"+86{phone}" not in app_module.verification_codes


def test_verify_code_is_single_use(client, app_module, app_env, phone_factory, production_sms):
    app_env(DEV_MODE="false")
    phone = phone_factory()
    code = _send_code_and_get(client, phone, production_sms)

    resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": code})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    assert body["dev_mode"] is False
    assert body["token"]
    assert body["user"]["phone"] == f"+86{phone}"
    assert f"+86{phone}" not in app_module.verification_codes

    # 同一验证码不能二次消费
    resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": code})

    assert resp.status_code == 404
    assert resp.get_json()["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# /api/jobs 用户隔离的补充边界
# ---------------------------------------------------------------------------

def test_jobs_endpoint_hides_legacy_job_without_owner(client, app_module, dev_login):
    """无归属的历史任务不对任何用户列出。"""
    token, _user = dev_login()
    job_id = f"s2-jobs-legacy-{uuid.uuid4()}"
    assert app_module.job_store.create(job_id, {
        "status": "queued", "filename": "legacy.pdf", "progress": 0,
    })
    try:
        payload = client.get("/api/jobs", headers=_headers(token)).get_json()

        assert isinstance(payload, list)
        assert all(job["job_id"] != job_id for job in payload)
        assert all(job["filename"] != "legacy.pdf" for job in payload)
    finally:
        app_module.job_store.delete(job_id)


def test_jobs_endpoint_admin_sees_only_own_jobs(
    client, app_module, dev_login, admin_token
):
    """管理员在列表接口上不越权：只看到自己的任务。"""
    admin, admin_user = admin_token
    _owner_token, owner = dev_login()

    own_job = f"s2-jobs-admin-{uuid.uuid4()}"
    other_job = f"s2-jobs-other-{uuid.uuid4()}"
    assert app_module.job_store.create(own_job, {
        "status": "queued", "filename": "admin.pdf", "progress": 0,
        "user_id": admin_user["id"],
    })
    assert app_module.job_store.create(other_job, {
        "status": "queued", "filename": "owner.pdf", "progress": 0,
        "user_id": owner["id"],
    })
    try:
        payload = client.get("/api/jobs", headers=_headers(admin)).get_json()

        job_ids = [job["job_id"] for job in payload]
        assert own_job in job_ids
        assert other_job not in job_ids
    finally:
        app_module.job_store.delete(own_job)
        app_module.job_store.delete(other_job)
