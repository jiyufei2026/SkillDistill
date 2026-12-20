"""本地模式（USE_LOCAL_DB=true）与 Supabase 语义对齐的端到端用例。

覆盖阶段 4 修复的两处"写了但没生效"缺口：
- `_InsertResult` 缺 execute()，导致 user_skills 落库与配额扣减在本地模式被
  except 静默吞掉；
- `QueryBuilder` 缺 limit()，导致 /api/featured-skills 在本地模式永久返回空列表。
"""

import io
import time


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


def test_upload_persists_skill_usage_and_quota(client, dev_login, small_pdf, db_client):
    """上传完成后配额 -1、累计用量 +1，且 user_skills 有对应行。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    user_id = user["id"]

    before = db_client.table("users").select("*").eq("id", user_id).execute().data
    assert len(before) == 1
    assert before[0]["remaining_tasks"] == 10
    assert before[0]["total_tasks_used"] == 0

    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(small_pdf), "parity.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        status = _wait_job(client, job_id, headers)
        assert status["status"] == "completed", status

        after = db_client.table("users").select("*").eq("id", user_id).execute().data
        assert after[0]["remaining_tasks"] == before[0]["remaining_tasks"] - 1
        assert after[0]["total_tasks_used"] == before[0]["total_tasks_used"] + 1

        skills = (
            db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        )
        assert len(skills) == 1
        assert skills[0]["user_id"] == user_id
        assert skills[0]["status"] == "completed"
        assert skills[0]["pdf_name"] == "parity.pdf"
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_featured_skills_returns_rows_in_local_mode(client, dev_login, db_client, unique_id):
    """本地模式下 /api/featured-skills 返回真实数据且字段完整。"""
    token, user = dev_login()
    job_id = unique_id("job")
    db_client.table("user_skills").insert(
        {
            "user_id": user["id"],
            "job_id": job_id,
            "pdf_name": "featured.pdf",
            "skills_count": 2,
            "status": "completed",
            "skills_data": {
                "skills": [
                    {
                        "skill_id": "parity-alpha",
                        "name": "Alpha",
                        "description": "first skill",
                    },
                    {
                        "skill_id": "parity-beta",
                        "name": "Beta",
                        "description": "second skill",
                    },
                ]
            },
        }
    ).execute()

    resp = client.get(
        "/api/featured-skills?limit=6",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert len(body["skills"]) == 2, body

    returned = {item["skill_id"]: item for item in body["skills"]}
    assert set(returned) == {"parity-alpha", "parity-beta"}
    assert returned["parity-alpha"]["name"] == "Alpha"
    assert returned["parity-alpha"]["description"] == "first skill"
    assert returned["parity-alpha"]["source"] == "featured.pdf"
