"""/api/jobs 的鉴权、归属隔离与字段白名单用例。"""

import io


def test_jobs_endpoint_returns_list_of_dicts(client, dev_login):
    token, _user = dev_login()
    resp = client.get("/api/jobs", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200

    payload = resp.get_json()
    assert isinstance(payload, list)
    for job in payload:
        assert isinstance(job, dict)
        assert isinstance(job.get("status"), str)
        assert isinstance(job.get("progress"), (int, float))


def test_jobs_endpoint_requires_auth(client):
    """未登录访问 /api/jobs 必须返回 401。"""
    assert client.get("/api/jobs").status_code == 401

    resp = client.get("/api/jobs", headers={"Authorization": "Bearer not-a-real-token"})
    assert resp.status_code == 401


def test_jobs_endpoint_includes_uploaded_job(client, app_module, dev_login, small_pdf):
    token, _user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(small_pdf), "jobs-list.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        stored = app_module.job_store.get(job_id)
        assert stored is not None, "上传后任务应已写入 job_store"
        assert "token" not in stored, "jobs[job_id] 不得保存登录令牌"

        payload = client.get("/api/jobs", headers=headers).get_json()
        assert isinstance(payload, list)
        matched = [job for job in payload if job.get("filename", "").endswith("jobs-list.pdf")]
        assert matched, "新上传的任务应出现在 /api/jobs 中"
        assert isinstance(matched[0].get("status"), str)
        assert matched[0]["job_id"] == job_id
    finally:
        # 不阻塞等待流水线结束：后台线程会自行跑完，产物都在临时目录里
        pass


def test_jobs_endpoint_hides_other_users_jobs(client, app_module, dev_login):
    """用户 A 只能看到自己的任务，看不到用户 B 的任务。"""
    token_a, user_a = dev_login()
    _token_b, user_b = dev_login()

    job_a = {"status": "queued", "filename": "a.pdf", "progress": 0, "user_id": user_a["id"]}
    job_b = {"status": "queued", "filename": "b.pdf", "progress": 0, "user_id": user_b["id"]}
    app_module.job_store.create("leak-test-a", job_a)
    app_module.job_store.create("leak-test-b", job_b)
    try:
        payload = client.get(
            "/api/jobs", headers={"Authorization": f"Bearer {token_a}"}
        ).get_json()

        job_ids = [job["job_id"] for job in payload]
        assert "leak-test-a" in job_ids
        assert "leak-test-b" not in job_ids
        assert all(job["filename"] != "b.pdf" for job in payload)
    finally:
        app_module.job_store.delete("leak-test-a")
        app_module.job_store.delete("leak-test-b")


def test_jobs_endpoint_uses_whitelisted_fields(client, app_module, dev_login):
    """响应字段必须走白名单：不含 token、手机号、内部字段。"""
    token, user = dev_login()
    job_id = "leak-test-whitelist"
    app_module.job_store.create(job_id, {
        "status": "queued",
        "filename": "whitelist.pdf",
        "progress": 0,
        "current_step": "Waiting",
        "uploaded_at": "2026-01-01T00:00:00",
        "total_skills": 0,
        "download_url": f"/download/{job_id}",
        "user_id": user["id"],
        "token": "secret-token",
        "phone": user["phone"],
        "should_stop": False,
        "output_file": "/tmp/should-not-leak.zip",
        "thread": None,
        "original_s3_key": "should-not-leak/key",
    })
    try:
        resp = client.get("/api/jobs", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200
        payload = resp.get_json()
        matched = [job for job in payload if job["job_id"] == job_id]
        assert matched, "当前用户的任务应出现在 /api/jobs 中"

        allowed = {
            "job_id", "status", "filename", "progress", "current_step",
            "uploaded_at", "total_skills", "download_url",
        }
        for job in matched:
            assert set(job) <= allowed, f"出现未在白名单中的字段: {set(job) - allowed}"
            for sensitive in ("token", "phone", "user_id", "should_stop",
                              "output_file", "thread", "original_s3_key"):
                assert sensitive not in job
    finally:
        app_module.job_store.delete(job_id)
