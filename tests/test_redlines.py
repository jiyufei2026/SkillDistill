"""三条红线的锚点用例。

这些用例断言的是"修复后应有的正确行为"，当前实现不满足，因此用
pytest.mark.xfail(strict=True) 标记：
- 当前失败 -> 记为 xfailed，不阻塞 CI；
- 一旦修复 -> 变为 XPASS，strict 模式下直接报错，提醒去掉 xfail 标记。
修复 PR 只需让对应用例转绿并删除标记即可。
"""

import json

import pytest


@pytest.mark.xfail(
    strict=True,
    reason=(
        "红线 R1：local_db.QueryBuilder.update()/delete() 在链式过滤条件生效前就提交，"
        "导致 .update(data).eq(...) 命中全表；此处以 update 作为最小锚点，delete 走同一代码路径"
    ),
)
def test_local_db_chain_update_must_not_touch_other_rows(db_client, unique_id):
    target = unique_id("user")
    bystander = unique_id("user")
    for uid in (target, bystander):
        db_client.table("users").insert(
            {
                "id": uid,
                "phone": "+861" + str(abs(hash(uid)) % 10**10).zfill(10),
                "remaining_tasks": 10,
                "total_tasks_used": 0,
                "is_active": True,
            }
        )

    # Supabase 风格链式调用：先 update 再 eq
    db_client.table("users").update({"total_tasks_used": 999}).eq("id", target).execute()

    bystander_rows = db_client.table("users").select("*").eq("id", bystander).execute().data
    assert bystander_rows[0]["total_tasks_used"] == 0


@pytest.mark.xfail(
    strict=True,
    reason="红线 R2：GET /api/jobs 无鉴权，且把 jobs 中保存的 token 原样返回给任意访客",
)
def test_jobs_endpoint_must_not_expose_tokens(client, app_module):
    job_id = "redline-jobs-token"
    app_module.jobs[job_id] = {
        "status": "queued",
        "filename": "redline.pdf",
        "progress": 0,
        "user_id": "redline-user",
        "token": "secret-token-should-not-leak",
    }
    try:
        resp = client.get("/api/jobs")
        assert resp.status_code == 200
        raw = json.dumps(resp.get_json(), ensure_ascii=False)
        assert "secret-token-should-not-leak" not in raw
    finally:
        app_module.jobs.pop(job_id, None)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "红线 R3：get_user_from_token 无条件接受 dev_token_ 前缀（非 DEV_MODE 也放行），"
        "且 is_admin 用手机号后缀匹配，可配合管理员尾号伪造管理员并绕过配额"
    ),
)
def test_dev_token_must_be_rejected_when_not_dev_mode(client, app_env):
    app_env(DEV_MODE="false")

    # 拆解后手机号为 +8613994239422，尾号命中默认 ADMIN_PHONE
    forged = "dev_token_dev_user__8613994239422"
    resp = client.get("/api/user/status", headers={"Authorization": f"Bearer {forged}"})

    assert resp.status_code == 401
