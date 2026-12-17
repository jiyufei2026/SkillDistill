"""/api/jobs 的返回结构用例。

只断言"存在性与类型"，不锁定 token 泄露等已知问题（见 test_redlines.py）。
"""


def test_jobs_endpoint_returns_list_of_dicts(client):
    resp = client.get("/api/jobs")
    assert resp.status_code == 200

    payload = resp.get_json()
    assert isinstance(payload, list)
    for job in payload:
        assert isinstance(job, dict)
        assert isinstance(job.get("status"), str)
        assert isinstance(job.get("progress"), (int, float))


def test_jobs_endpoint_includes_uploaded_job(client, dev_login, small_pdf):
    import io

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
        payload = client.get("/api/jobs").get_json()
        assert isinstance(payload, list)
        matched = [job for job in payload if job.get("filename", "").endswith("jobs-list.pdf")]
        assert matched, "新上传的任务应出现在 /api/jobs 中"
        assert isinstance(matched[0].get("status"), str)
    finally:
        # 不阻塞等待流水线结束：后台线程会自行跑完，产物都在临时目录里
        pass
