"""停炉任务可见性（阶段 6 收口：最后一条 xfail 转正）。

三条用户可见的行为：

- stopped 落 `user_skills`（status='stopped'），刷新/重启后 `/api/user/skills` 仍列得出来；
- 停炉不计次：预占已归还，`remaining_tasks` 复原且 `total_tasks_used` 不增加；
- 前端把 stopped 单独渲染成「已停炉」+ 可读原因，不复用失败文案（炉损/未铸成）。

前端两条用例是对 `templates/index.html` 的契约断言：仓库没有 JS 运行环境，
只能钉住「映射与文案」这两处关键分支，防止回归成失败态。
"""

import shutil
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _create_job(app_module, job_id, user_id, status="processing", **extra):
    data = {
        "status": status,
        "filename": "book.pdf",
        "original_filename": "book.pdf",
        "progress": 40,
        "current_step": "处理中",
        "user_id": user_id,
    }
    data.update(extra)
    assert app_module.job_store.create(job_id, data), f"任务创建失败: {job_id}"


def _cleanup_job(app_module, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(app_module.OUTPUT_FOLDER / job_id, ignore_errors=True)


def test_stopped_row_survives_memory_loss(client, app_module, dev_login, db_client):
    """停炉后落库；内存记录消失（模拟重启）后 /api/user/skills 仍能列出。"""
    token, user = dev_login()
    job_id = f"stopped-persist-{uuid.uuid4()}"
    _create_job(app_module, job_id, user["id"])

    try:
        resp = client.post(f"/api/stop/{job_id}", headers=_auth(token))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.get(job_id)["status"] == "stopped"

        rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        assert len(rows) == 1, "停炉必须落 user_skills 行"
        assert rows[0]["status"] == "stopped"
        assert rows[0]["user_id"] == user["id"]
        assert rows[0]["skills_count"] == 0
        assert rows[0]["pdf_name"] == "book.pdf"

        # 模拟进程重启：内存任务没了，只剩 DB 行
        app_module.job_store.delete(job_id)
        assert app_module.job_store.contains(job_id) is False

        body = client.get("/api/user/skills", headers=_auth(token)).get_json()
        statuses = {skill.get("job_id"): skill.get("status") for skill in body["skills"]}
        assert statuses.get(job_id) == "stopped"
    finally:
        _cleanup_job(app_module, job_id)
        db_client.table("user_skills").delete().eq("job_id", job_id).execute()


def test_stopped_job_does_not_consume_quota(client, app_module, dev_login, db_client):
    """停炉不计次：预占归还，remaining_tasks 复原且 total_tasks_used 不增加。"""
    token, user = dev_login()
    job_id = f"stopped-quota-{uuid.uuid4()}"

    reserved, remaining = app_module._reserve_quota(
        job_id, {"id": user["id"], "phone": user["phone"]}
    )
    assert reserved is True
    assert remaining == 9

    _create_job(app_module, job_id, user["id"])
    try:
        resp = client.post(f"/api/stop/{job_id}", headers=_auth(token))
        assert resp.status_code == 200, resp.get_data(as_text=True)

        users = db_client.table("users").select("*").eq("id", user["id"]).execute().data
        assert users[0]["remaining_tasks"] == 10, "停炉必须归还预占"
        assert users[0]["total_tasks_used"] == 0, "停炉不得计次"

        rows = db_client.table("user_skills").select("status, skills_count").eq(
            "job_id", job_id
        ).execute().data
        assert rows and rows[0]["status"] == "stopped"
        assert rows[0]["skills_count"] == 0
    finally:
        _cleanup_job(app_module, job_id)
        db_client.table("user_skills").delete().eq("job_id", job_id).execute()


def test_load_data_maps_stopped_to_its_own_status():
    """loadData() 必须把 stopped 映射成 stopped，而不是落到 error（炉损）。"""
    assert "skill.status === 'stopped' ? 'stopped'" in INDEX_HTML


def test_stopped_card_has_own_label_and_reason():
    """停炉卡片用「已停炉」+ 中性配色与可读原因，不复用失败文案。"""
    start = INDEX_HTML.index("book.status === 'stopped'")
    end = INDEX_HTML.index("book.status === 'failed'", start)
    branch = INDEX_HTML[start:end]

    assert "已停炉" in branch
    assert "未铸成" not in branch, "停炉不得渲染成失败态"
    assert "炉损" not in branch
    assert "statusClass = ' stopped'" in branch

    # 可读原因：单独一段文案，明确「手动停止」且不出现失败措辞
    marker = '<div class="book-card-stopped-msg">'
    assert marker in INDEX_HTML
    reason_start = INDEX_HTML.index(marker)
    reason_block = INDEX_HTML[reason_start:reason_start + 200]
    assert "手动停止" in reason_block
    assert "炉损" not in reason_block
