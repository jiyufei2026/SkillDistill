"""结果类路由的归属校验用例（审计项 R8）。

覆盖 /download、/api/metadata、/api/skill、/api/local-download 四条路由：
无 token → 401；他人任务 → 403；本人 → 200；另有跨用户交叉访问用例。
"""

import io
import json
import os
import shutil
import time
import uuid
import zipfile
from pathlib import Path


def _make_completed_job(app_module, user_id, job_id):
    """在输出目录造一个已完成任务（含 metadata.json / SKILL.md / ZIP）。"""
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps(
            {"source": "book.pdf", "total_skills": 1, "skills": ["demo-skill"]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (output_dir / "SKILL.md").write_text("# demo skill\n", encoding="utf-8")
    zip_path = output_dir / "skills_output.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("SKILL.md", "# demo skill\n")

    app_module.job_store.create(job_id, {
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


def _local_storage_path(user_id, job_id, name="book.pdf"):
    """返回本地存储下的相对 key，并确保文件存在。"""
    root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    path = root / "uploads" / user_id / job_id / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"PK\x03\x04 local zip")
    return f"uploads/{user_id}/{job_id}/{name}"


def _cleanup_local(user_id, job_id):
    root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    shutil.rmtree(root / "uploads" / user_id / job_id, ignore_errors=True)


# ---------------------------------------------------------------------------
# /download/<job_id>
# ---------------------------------------------------------------------------

def test_download_requires_token(client, app_module, dev_login):
    _token, user = dev_login()
    job_id = f"r8-dl-{uuid.uuid4()}"
    _make_completed_job(app_module, user["id"], job_id)
    try:
        assert client.get(f"/download/{job_id}").status_code == 401
        assert client.get(
            f"/download/{job_id}", headers={"Authorization": "Bearer not-a-real-token"}
        ).status_code == 401
    finally:
        _cleanup_job(app_module, job_id)


def test_download_rejects_other_user(client, app_module, dev_login):
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = f"r8-dl-{uuid.uuid4()}"
    _make_completed_job(app_module, user_a["id"], job_id)
    try:
        resp = client.get(f"/download/{job_id}", headers={"Authorization": f"Bearer {token_b}"})
        assert resp.status_code == 403
    finally:
        _cleanup_job(app_module, job_id)


def test_download_allows_owner(client, app_module, dev_login):
    token, user = dev_login()
    job_id = f"r8-dl-{uuid.uuid4()}"
    _make_completed_job(app_module, user["id"], job_id)
    try:
        resp = client.get(f"/download/{job_id}", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.data.startswith(b"PK"), "下载内容不是 ZIP"
    finally:
        _cleanup_job(app_module, job_id)


# ---------------------------------------------------------------------------
# /api/metadata/<job_id>
# ---------------------------------------------------------------------------

def test_metadata_requires_token(client, app_module, dev_login):
    _token, user = dev_login()
    job_id = f"r8-meta-{uuid.uuid4()}"
    _make_completed_job(app_module, user["id"], job_id)
    try:
        assert client.get(f"/api/metadata/{job_id}").status_code == 401
        assert client.get(
            f"/api/metadata/{job_id}", headers={"Authorization": "Bearer not-a-real-token"}
        ).status_code == 401
    finally:
        _cleanup_job(app_module, job_id)


def test_metadata_rejects_other_user(client, app_module, dev_login):
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = f"r8-meta-{uuid.uuid4()}"
    _make_completed_job(app_module, user_a["id"], job_id)
    try:
        resp = client.get(f"/api/metadata/{job_id}", headers={"Authorization": f"Bearer {token_b}"})
        assert resp.status_code == 403
    finally:
        _cleanup_job(app_module, job_id)


def test_metadata_allows_owner(client, app_module, dev_login):
    token, user = dev_login()
    job_id = f"r8-meta-{uuid.uuid4()}"
    _make_completed_job(app_module, user["id"], job_id)
    try:
        resp = client.get(f"/api/metadata/{job_id}", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["total_skills"] == 1
    finally:
        _cleanup_job(app_module, job_id)


# ---------------------------------------------------------------------------
# /api/skill/<job_id>/<skill_file>
# ---------------------------------------------------------------------------

def test_skill_file_requires_token(client, app_module, dev_login):
    _token, user = dev_login()
    job_id = f"r8-skill-{uuid.uuid4()}"
    _make_completed_job(app_module, user["id"], job_id)
    try:
        assert client.get(f"/api/skill/{job_id}/SKILL.md").status_code == 401
        assert client.get(
            f"/api/skill/{job_id}/SKILL.md", headers={"Authorization": "Bearer not-a-real-token"}
        ).status_code == 401
    finally:
        _cleanup_job(app_module, job_id)


def test_skill_file_rejects_other_user(client, app_module, dev_login):
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = f"r8-skill-{uuid.uuid4()}"
    _make_completed_job(app_module, user_a["id"], job_id)
    try:
        resp = client.get(
            f"/api/skill/{job_id}/SKILL.md", headers={"Authorization": f"Bearer {token_b}"}
        )
        assert resp.status_code == 403
    finally:
        _cleanup_job(app_module, job_id)


def test_skill_file_allows_owner(client, app_module, dev_login):
    token, user = dev_login()
    job_id = f"r8-skill-{uuid.uuid4()}"
    _make_completed_job(app_module, user["id"], job_id)
    try:
        resp = client.get(
            f"/api/skill/{job_id}/SKILL.md", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert "demo skill" in resp.get_data(as_text=True)
    finally:
        _cleanup_job(app_module, job_id)


# ---------------------------------------------------------------------------
# /api/local-download/<path>
# ---------------------------------------------------------------------------

def test_local_download_requires_token(client, dev_login):
    _token, user = dev_login()
    job_id = f"r8-local-{uuid.uuid4()}"
    key = _local_storage_path(user["id"], job_id)
    try:
        assert client.get(f"/api/local-download/{key}").status_code == 401
        assert client.get(
            f"/api/local-download/{key}", headers={"Authorization": "Bearer not-a-real-token"}
        ).status_code == 401
    finally:
        _cleanup_local(user["id"], job_id)


def test_local_download_rejects_other_user_and_unknown_owner(client, dev_login):
    _token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = f"r8-local-{uuid.uuid4()}"
    key = _local_storage_path(user_a["id"], job_id)
    try:
        resp = client.get(f"/api/local-download/{key}", headers={"Authorization": f"Bearer {token_b}"})
        assert resp.status_code == 403

        # 无法解析 user 段的路径默认拒绝，不能仅凭前缀放行
        for unresolvable in (f"misc/{job_id}/output.zip", f"book-{job_id}.zip"):
            resp = client.get(
                f"/api/local-download/{unresolvable}",
                headers={"Authorization": f"Bearer {token_b}"},
            )
            assert resp.status_code == 403, unresolvable
    finally:
        _cleanup_local(user_a["id"], job_id)


def test_local_download_allows_owner(client, dev_login):
    token, user = dev_login()
    job_id = f"r8-local-{uuid.uuid4()}"
    key = _local_storage_path(user["id"], job_id)
    try:
        resp = client.get(f"/api/local-download/{key}", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.data.startswith(b"PK")
    finally:
        _cleanup_local(user["id"], job_id)


def test_path_owner_rejects_non_normalized_paths(app_module):
    """归属解析必须先归一化：..、.、空段、反斜杠都不可解析。"""
    owner = app_module._path_owner
    # 正常嵌套路径
    assert owner("skills/u1/j1/output.zip") == "u1"
    assert owner("uploads/u1/j1/book.pdf") == "u1"
    # 越权形态
    assert owner("skills/u1/../u2/j1/output.zip") is None
    assert owner("skills/u1/./j1/output.zip") is None
    assert owner("skills//u1/j1/output.zip") is None
    assert owner("skills/u1/j1/output.zip/") is None
    assert owner("skills\\u1\\j1\\output.zip") is None
    assert owner("/skills/u1/j1/output.zip") is None
    assert owner("skills/u1") is None
    assert owner("") is None


def test_local_download_rejects_path_traversal(client, dev_login):
    """自己的 user 段 + .. 不能拿到他人产物（含百分号编码形态）。"""
    token_a, user_a = dev_login()
    token_b, user_b = dev_login()
    job_id = f"r8-trav-{uuid.uuid4()}"

    root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    target = root / "skills" / user_a["id"] / job_id / "output.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"PK\x03\x04 secret zip")

    headers_b = {"Authorization": f"Bearer {token_b}"}
    try:
        resp = client.get(
            f"/api/local-download/skills/{user_b['id']}/../{user_a['id']}/{job_id}/output.zip",
            headers=headers_b,
        )
        assert resp.status_code == 403, resp.get_data(as_text=True)

        resp = client.get(
            f"/api/local-download/skills/{user_b['id']}/%2e%2e/{user_a['id']}/{job_id}/output.zip",
            headers=headers_b,
        )
        assert resp.status_code == 403, resp.get_data(as_text=True)

        for raw in (
            f"skills\\{user_a['id']}\\{job_id}\\output.zip",
            f"skills//{user_a['id']}/{job_id}/output.zip",
            f"skills/{user_a['id']}/./{job_id}/output.zip",
        ):
            resp = client.get(f"/api/local-download/{raw}", headers=headers_b)
            assert resp.status_code == 403, raw

        # 正常嵌套路径（本人）仍然可下载
        resp = client.get(
            f"/api/local-download/skills/{user_a['id']}/{job_id}/output.zip",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.data.startswith(b"PK")
    finally:
        shutil.rmtree(root / "skills" / user_a["id"] / job_id, ignore_errors=True)


# ---------------------------------------------------------------------------
# 跨用户：A 上传后，B 用 A 的 job_id 访问四条路由全部 403
# ---------------------------------------------------------------------------

def test_cross_user_cannot_access_uploaded_job(client, dev_login, small_pdf):
    token_a, user_a = dev_login()
    token_b, _user_b = dev_login()

    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    resp = client.post(
        "/api/upload",
        headers=headers_a,
        data={"file": (io.BytesIO(small_pdf), "cross-user.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    local_key = f"uploads/{user_a['id']}/{job_id}/cross-user.pdf"
    try:
        assert client.get(f"/download/{job_id}", headers=headers_b).status_code == 403
        assert client.get(f"/api/metadata/{job_id}", headers=headers_b).status_code == 403
        assert client.get(f"/api/skill/{job_id}/demo-skill", headers=headers_b).status_code == 403
        assert client.get(f"/api/local-download/{local_key}", headers=headers_b).status_code == 403
    finally:
        # 等后台流水线跑完再删除，避免删除后线程回写 jobs 触发 KeyError
        deadline = time.time() + 300
        while time.time() < deadline:
            status = client.get(f"/api/status/{job_id}", headers=headers_a).get_json()
            if status.get("status") in ("completed", "failed", "stopped"):
                break
            time.sleep(0.5)
        client.delete(f"/api/delete/{job_id}", headers=headers_a)
