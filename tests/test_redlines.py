"""三条红线的锚点用例。

这些用例断言的是"修复后应有的正确行为"。红线未修复时用
pytest.mark.xfail(strict=True) 标记（当前失败 -> xfailed；修复后 -> XPASS
在 strict 模式下报错，提醒去掉标记）。修复 PR 让对应用例转绿并删除标记即可。

R1（local_db 链式 update/delete 全表误伤）、R2（/api/jobs 未鉴权且泄露 token）、
R3（dev_token_ 伪造身份与管理员）均已修复，用例全部转正为普通回归用例。
"""

import json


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


def test_jobs_endpoint_must_not_expose_tokens(client, app_module, dev_login):
    token, user = dev_login()
    job_id = "redline-jobs-token"
    app_module.job_store.create(job_id, {
        "status": "queued",
        "filename": "redline.pdf",
        "progress": 0,
        "user_id": user["id"],
        "token": "secret-token-should-not-leak",
    })
    try:
        resp = client.get("/api/jobs", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200
        raw = json.dumps(resp.get_json(), ensure_ascii=False)
        assert "secret-token-should-not-leak" not in raw
    finally:
        app_module.job_store.delete(job_id)


def test_dev_token_must_be_rejected_when_not_dev_mode(client, app_env):
    app_env(DEV_MODE="false")

    # 合法手机号后缀的 dev token，在非 DEV 模式下也不得被接受
    forged = "dev_token_dev_user__8613800138001"
    resp = client.get("/api/user/status", headers={"Authorization": f"Bearer {forged}"})

    assert resp.status_code == 401
