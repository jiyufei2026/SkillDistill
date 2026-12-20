"""归属持久化与三条恢复路径的用例（阶段 4 切片 1）。

覆盖 docs/storage-consistency.md §4 的验收点：
- 打包后、上传前把 user_id 写进 metadata.json，但 ZIP 内的 metadata 保持原样；
- 三条恢复路径（磁盘 / DB / `/api/status` 孤儿）都带出 user_id，恢复任务出现在
  所属用户的 /api/jobs；
- 归属优先级 DB > metadata（DB owner=B、metadata owner=A 时按 B 鉴权）；
- 磁盘恢复不留后缀名任务，墓碑 id 不复活；
- DB 行缺失时按 metadata 归属鉴权（本人 200、他人 403）；
- 无归属（legacy）任务不列出、非管理员 403、管理员可下载；
- 伪造含 `/` 的 user_id token 一律 401 且不产生错位存储路径；
- key 段白名单 `[A-Za-z0-9._+@-]{1,128}` 的正反例。
"""

import io
import json
import os
import shutil
import time
import uuid
import zipfile
from pathlib import Path

import pytest


def _wait_job(client, job_id, headers, timeout=300):
    """轮询任务直到进入终态，返回最后一次状态体。"""
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        resp = client.get(f"/api/status/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        status = resp.get_json()
        if status["status"] in ("completed", "failed", "stopped"):
            return status
        time.sleep(0.5)
    raise AssertionError(f"任务未在 {timeout}s 内结束: {status}")


def _make_output_dir(app_module, job_id, metadata, with_zip=True):
    """按完成态造输出目录：metadata.json + SKILL.md + skills_output.zip。"""
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False), encoding="utf-8"
    )
    (output_dir / "SKILL.md").write_text("# demo skill\n", encoding="utf-8")
    if with_zip:
        with zipfile.ZipFile(output_dir / "skills_output.zip", "w") as zf:
            zf.writestr("SKILL.md", "# demo skill\n")
    return output_dir


def _cleanup(app_module, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(app_module.OUTPUT_FOLDER / job_id, ignore_errors=True)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _listed_job_ids(client, token):
    resp = client.get("/api/jobs", headers=_auth(token))
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return [item["job_id"] for item in resp.get_json()]


def test_upload_writes_ownership_into_metadata(client, app_module, dev_login, small_pdf):
    """打包之后补写归属：热目录与对象存储都有，ZIP 内始终没有。"""
    token, user = dev_login()
    headers = _auth(token)
    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(small_pdf), "ownership.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        status = _wait_job(client, job_id, headers)
        assert status["status"] == "completed", status

        hot_metadata = json.loads(
            (app_module.OUTPUT_FOLDER / job_id / "metadata.json").read_text(encoding="utf-8")
        )
        assert hot_metadata["job_id"] == job_id
        assert hot_metadata["user_id"] == user["id"]

        stored_metadata_path = (
            Path(os.environ["LOCAL_DATA_DIR"])
            / "storage"
            / "skills"
            / user["id"]
            / job_id
            / "metadata.json"
        )
        assert stored_metadata_path.exists(), "对象存储侧缺少 metadata.json"
        stored_metadata = json.loads(stored_metadata_path.read_text(encoding="utf-8"))
        assert stored_metadata["job_id"] == job_id
        assert stored_metadata["user_id"] == user["id"]

        with zipfile.ZipFile(app_module.OUTPUT_FOLDER / job_id / "skills_output.zip") as zf:
            zipped_metadata = json.loads(zf.read("metadata.json").decode("utf-8"))
        # 补写晚于打包：可转发的 ZIP 里不得出现用户标识
        assert "user_id" not in zipped_metadata
        assert "job_id" not in zipped_metadata

        # 临时文件 + os.replace 原子替换：不应残留 metadata.json.tmp
        assert not (app_module.OUTPUT_FOLDER / job_id / "metadata.json.tmp").exists()
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_restore_from_disk_keeps_owner_in_jobs_list(client, app_module, dev_login):
    """磁盘恢复的任务带 user_id，并出现在该用户的 /api/jobs。"""
    token, user = dev_login()
    job_id = f"owner-disk-{uuid.uuid4()}"
    _make_output_dir(
        app_module,
        job_id,
        {
            "source": f"/tmp/pdf2skills_uploads/{job_id}_owner.pdf",
            "total_skills": 1,
            "job_id": job_id,
            "user_id": user["id"],
        },
    )

    try:
        assert not app_module.job_store.contains(job_id)
        app_module.restore_jobs_from_disk()

        job = app_module.job_store.get(job_id)
        assert job is not None, "磁盘恢复没有建出任务"
        assert job["user_id"] == user["id"]
        # 恢复时的展示名不应带上传临时目录与前缀
        assert job["filename"] == "owner.pdf"

        assert job_id in _listed_job_ids(client, token)
    finally:
        _cleanup(app_module, job_id)


def test_metadata_owner_allows_owner_download_without_db_row(client, app_module, dev_login):
    """DB 行缺失、仅 metadata 有归属时：本人可下载，他人 403。"""
    token_a, user_a = dev_login()
    token_b, _user_b = dev_login()
    job_id = f"owner-meta-{uuid.uuid4()}"
    _make_output_dir(
        app_module,
        job_id,
        {"source": "book.pdf", "total_skills": 1, "job_id": job_id, "user_id": user_a["id"]},
    )

    try:
        # 不写 user_skills 行：归属只能来自 metadata
        app_module.restore_jobs_from_disk()
        job = app_module.job_store.get(job_id)
        assert job is not None
        assert job["user_id"] == user_a["id"]

        resp = client.get(f"/download/{job_id}", headers=_auth(token_a))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.data.startswith(b"PK")

        resp = client.get(f"/download/{job_id}", headers=_auth(token_b))
        assert resp.status_code == 403
    finally:
        _cleanup(app_module, job_id)


def test_restore_legacy_metadata_is_unowned(client, app_module, dev_login, app_env):
    """无归属任务：不出现在任何用户列表，非管理员 403，管理员可下载。"""
    admin_token, admin_user = dev_login()
    other_token, _other_user = dev_login()
    # 必须在两次登录之后再提升管理员，否则两个账号都会成为管理员
    app_env(ADMIN_PHONES=admin_user["phone"])

    job_id = f"owner-legacy-{uuid.uuid4()}"
    _make_output_dir(app_module, job_id, {"source": "book.pdf", "total_skills": 1})

    try:
        app_module.restore_jobs_from_disk()
        job = app_module.job_store.get(job_id)
        assert job is not None
        assert job.get("user_id") is None
        assert job.get("owner_state") == "unknown"

        assert client.get(f"/download/{job_id}", headers=_auth(other_token)).status_code == 403
        for token in (admin_token, other_token):
            assert job_id not in _listed_job_ids(client, token)

        # 管理员可读，便于运维导出
        resp = client.get(f"/download/{job_id}", headers=_auth(admin_token))
        assert resp.status_code == 200, resp.get_data(as_text=True)
    finally:
        _cleanup(app_module, job_id)


def test_forged_token_with_slash_is_rejected(client, app_module, small_pdf):
    """含 `/` 的 user_id 一律 401，且不产生错位存储路径。"""
    storage_root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    forged_token = "dev_token_user_13800138000/../../../etc"

    headers = _auth(forged_token)
    assert client.get("/api/jobs", headers=headers).status_code == 401

    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(small_pdf), "forged.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 401

    # 没有按伪造 user 段写出任何对象（含 uploads/ 原件）
    offenders = []
    if storage_root.exists():
        for path in storage_root.rglob("*"):
            relative = path.relative_to(storage_root)
            if path.name == "forged.pdf" or "user_13800138000" in relative.parts:
                offenders.append(str(relative))
    assert not offenders, f"伪造 user_id 产生了存储路径: {offenders}"


# ---------------------------------------------------------------------------
# 三条恢复路径：DB 恢复 / /api/status 孤儿恢复 / DB 优先于 metadata
# ---------------------------------------------------------------------------

def _insert_skill_row(db_client, user_id, job_id, pdf_name="book.pdf", status="completed"):
    """写一条 user_skills 行（归属权威来源）。"""
    db_client.table("user_skills").insert({
        "user_id": user_id,
        "job_id": job_id,
        "pdf_name": pdf_name,
        "skills_count": 1,
        "status": status,
    }).execute()


def _delete_skill_row(db_client, job_id):
    db_client.table("user_skills").delete().eq("job_id", job_id).execute()


def test_restore_from_database_keeps_owner_in_jobs_list(client, app_module, dev_login, db_client):
    """DB 恢复：user_skills 行是归属来源，恢复后该用户可见。"""
    token, user = dev_login()
    job_id = f"owner-db-{uuid.uuid4()}"
    _insert_skill_row(db_client, user["id"], job_id, pdf_name="db-book.pdf")

    try:
        assert not app_module.job_store.contains(job_id)
        app_module.restore_jobs_from_database()

        job = app_module.job_store.get(job_id)
        assert job is not None, "DB 恢复没有建出任务"
        assert job["user_id"] == user["id"]
        assert job["filename"] == "db-book.pdf"

        assert job_id in _listed_job_ids(client, token)
    finally:
        _delete_skill_row(db_client, job_id)
        _cleanup(app_module, job_id)


def test_status_orphan_restore_keeps_owner_and_respects_tombstone(client, app_module, dev_login):
    """/api/status 孤儿恢复带出 user_id；墓碑 id 不复活（404）。"""
    token, user = dev_login()
    job_id = f"owner-status-{uuid.uuid4()}"
    _make_output_dir(
        app_module,
        job_id,
        {"source": "book.pdf", "total_skills": 1, "job_id": job_id, "user_id": user["id"]},
    )

    try:
        assert not app_module.job_store.contains(job_id)
        resp = client.get(f"/api/status/{job_id}", headers=_auth(token))  # 仅目录存在，走孤儿恢复
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["status"] == "completed"

        job = app_module.job_store.get(job_id)
        assert job is not None, "孤儿恢复没有建出任务"
        assert job["user_id"] == user["id"]

        assert job_id in _listed_job_ids(client, token)

        # 已删除（墓碑）的 id 即使目录与 metadata 还在，也不得被 /api/status 复活
        app_module.job_store.delete(job_id)
        resp = client.get(f"/api/status/{job_id}", headers=_auth(token))
        assert resp.status_code == 404, resp.get_data(as_text=True)
        assert not app_module.job_store.contains(job_id)
    finally:
        _cleanup(app_module, job_id)


def test_restore_prefers_db_owner_over_metadata(client, app_module, dev_login, db_client):
    """DB 行 owner=B、metadata owner=A 时按 B 恢复：A 403、B 200。"""
    token_a, user_a = dev_login()
    token_b, user_b = dev_login()
    job_id = f"owner-priority-{uuid.uuid4()}"
    _make_output_dir(
        app_module,
        job_id,
        {"source": "book.pdf", "total_skills": 1, "job_id": job_id, "user_id": user_a["id"]},
    )
    _insert_skill_row(db_client, user_b["id"], job_id)

    try:
        app_module.restore_jobs_from_disk()

        job = app_module.job_store.get(job_id)
        assert job is not None
        assert job["user_id"] == user_b["id"], "DB 归属必须优先于 metadata"

        assert client.get(f"/download/{job_id}", headers=_auth(token_a)).status_code == 403
        resp = client.get(f"/download/{job_id}", headers=_auth(token_b))
        assert resp.status_code == 200, resp.get_data(as_text=True)
    finally:
        _delete_skill_row(db_client, job_id)
        _cleanup(app_module, job_id)


# ---------------------------------------------------------------------------
# key 段白名单（设计 §2.2：`[A-Za-z0-9._+@-]{1,128}`）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [
    "",
    ".",
    "..",
    "a/b",
    "a\\b",
    "a\x00b",
    "a b",
    " a",
    "a ",
    "a\tb",
    "a" * 129,
    "user:1",
    "../x",
    None,
    123,
])
def test_is_safe_key_segment_rejects_unsafe_values(app_module, value):
    assert app_module._is_safe_key_segment(value) is False


@pytest.mark.parametrize("value", [
    "a",
    "0",
    "user_+8613800138000_ab12cd34",
    "A.b-c_d+e@f",
    "x" * 128,
])
def test_is_safe_key_segment_accepts_valid_segments(app_module, value):
    assert app_module._is_safe_key_segment(value) is True


# ---------------------------------------------------------------------------
# B2：启动期不再逐目录查库 + DB 故障熔断
# ---------------------------------------------------------------------------

def test_restore_uses_db_row_mapping_without_lookup(client, app_module, dev_login, monkeypatch):
    """传入 DB 瘦映射时磁盘恢复不查库：owner/filename 都来自映射，且不抛异常。"""
    _token, user = dev_login()
    job_id = f"owner-mapping-{uuid.uuid4()}"
    _make_output_dir(app_module, job_id, {"source": "hot.pdf", "total_skills": 1})

    def _boom(*args, **kwargs):
        raise AssertionError("磁盘恢复不应逐目录查库")

    monkeypatch.setattr(app_module, "_fetch_skill_row", _boom)
    try:
        # 查库即抛错：能正常返回说明走的是映射，而不是 _fetch_skill_row
        app_module.restore_jobs_from_disk(
            {job_id: {"user_id": user["id"], "pdf_name": "mapped.pdf"}}
        )

        job = app_module.job_store.get(job_id)
        assert job is not None, "映射存在时任务仍应被恢复"
        assert job["user_id"] == user["id"], "owner 必须来自 DB 映射"
        assert job["filename"] == "mapped.pdf", "文件名必须来自映射的 pdf_name"
    finally:
        _cleanup(app_module, job_id)


def test_fetch_skill_row_breaker_limits_db_calls(client, app_module, monkeypatch):
    """DB 恒失败时熔断：两个目录只触发 1 次 get_supabase_client，任务降级为 legacy。"""
    calls = {"n": 0}

    def _always_fail(*args, **kwargs):
        calls["n"] += 1
        raise TimeoutError("simulated supabase timeout")

    job_ids = [f"owner-breaker-{uuid.uuid4()}", f"owner-breaker-{uuid.uuid4()}"]
    for job_id in job_ids:
        _make_output_dir(app_module, job_id, {"source": "book.pdf", "total_skills": 1})

    monkeypatch.setattr(app_module, "get_supabase_client", _always_fail)
    try:
        app_module.restore_jobs_from_disk()  # db_rows=None：按需查库，首败即熔断
        assert calls["n"] == 1, f"熔断失效：get_supabase_client 被调用 {calls['n']} 次"

        for job_id in job_ids:
            job = app_module.job_store.get(job_id)
            assert job is not None, f"DB 不可用时仍应按 metadata/legacy 恢复: {job_id}"
            assert job.get("user_id") is None
            assert job.get("owner_state") == "unknown"
    finally:
        for job_id in job_ids:
            _cleanup(app_module, job_id)


