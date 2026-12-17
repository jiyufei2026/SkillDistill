"""local_db（USE_LOCAL_DB=true 时的 SQLite 适配器）基础 CRUD 用例。"""

from datetime import datetime, timedelta

import pytest


def _insert_user(db_client, uid, phone):
    return db_client.table("users").insert(
        {
            "id": uid,
            "phone": phone,
            "remaining_tasks": 10,
            "total_tasks_used": 0,
            "is_active": True,
        }
    )


def _insert_skill(db_client, user_id, job_id, status="completed", **extra):
    payload = {
        "user_id": user_id,
        "job_id": job_id,
        "pdf_name": f"{job_id}.pdf",
        "skills_count": 1,
        "status": status,
    }
    payload.update(extra)
    return db_client.table("user_skills").insert(payload)


def _phone(uid):
    return "+861" + str(abs(hash(uid)) % 10**10).zfill(10)


def test_insert_then_select(db_client, unique_id):
    uid = unique_id("user")
    phone = "+861" + str(abs(hash(uid)) % 10**10).zfill(10)

    created = _insert_user(db_client, uid, phone)
    assert created.data
    assert created.data[0]["id"] == uid
    assert created.data[0]["remaining_tasks"] == 10

    rows = db_client.table("users").select("*").eq("id", uid).execute().data
    assert len(rows) == 1
    assert rows[0]["phone"] == phone
    assert rows[0]["is_active"] is True


def test_update_single_row_with_filter_first(db_client, unique_id):
    """正确链式顺序（先 eq 再 update）只应影响目标行。"""
    target = unique_id("user")
    bystander = unique_id("user")
    _insert_user(db_client, target, "+861" + str(abs(hash(target)) % 10**10).zfill(10))
    _insert_user(db_client, bystander, "+861" + str(abs(hash(bystander)) % 10**10).zfill(10))

    db_client.table("users").eq("id", target).update({"remaining_tasks": 3}).execute()

    target_rows = db_client.table("users").select("*").eq("id", target).execute().data
    assert target_rows[0]["remaining_tasks"] == 3

    bystander_rows = db_client.table("users").select("*").eq("id", bystander).execute().data
    assert bystander_rows[0]["remaining_tasks"] == 10


def test_update_before_filter_touches_only_target_row(db_client, unique_id):
    """Supabase 风格乱序链式（先 update 再 eq）也只应影响目标行。"""
    target = unique_id("user")
    bystander = unique_id("user")
    _insert_user(db_client, target, _phone(target))
    _insert_user(db_client, bystander, _phone(bystander))

    result = (
        db_client.table("users")
        .update({"remaining_tasks": 4})
        .eq("id", target)
        .execute()
    )

    assert result.count == 1
    target_rows = db_client.table("users").select("*").eq("id", target).execute().data
    assert target_rows[0]["remaining_tasks"] == 4

    bystander_rows = db_client.table("users").select("*").eq("id", bystander).execute().data
    assert bystander_rows[0]["remaining_tasks"] == 10


def test_delete_before_filter_deletes_only_target_row(db_client, unique_id):
    """先 delete 再 eq 的链式顺序，只应删除目标行。"""
    target = unique_id("user")
    bystander = unique_id("user")
    _insert_user(db_client, target, _phone(target))
    _insert_user(db_client, bystander, _phone(bystander))

    result = db_client.table("users").delete().eq("id", target).execute()

    assert result.count == 1
    assert db_client.table("users").select("*").eq("id", target).execute().data == []
    bystander_rows = db_client.table("users").select("*").eq("id", bystander).execute().data
    assert len(bystander_rows) == 1


def test_update_with_multiple_filters_hits_exact_rows(db_client, unique_id):
    """多个 .eq() 条件应按 AND 组合，仅命中同时满足的行。"""
    user_a = unique_id("user")
    user_b = unique_id("user")
    job_a_done = unique_id("job")
    job_a_failed = unique_id("job")
    job_b_done = unique_id("job")
    _insert_skill(db_client, user_a, job_a_done, status="completed")
    _insert_skill(db_client, user_a, job_a_failed, status="failed")
    _insert_skill(db_client, user_b, job_b_done, status="completed")

    result = (
        db_client.table("user_skills")
        .update({"skills_count": 99})
        .eq("user_id", user_a)
        .eq("status", "completed")
        .execute()
    )

    assert result.count == 1
    rows = db_client.table("user_skills").select("*").execute().data
    counts = {row["job_id"]: row["skills_count"] for row in rows}
    assert counts[job_a_done] == 99
    assert counts[job_a_failed] == 1
    assert counts[job_b_done] == 1


def test_unfiltered_update_is_rejected(db_client, unique_id):
    """无条件 update 会整表误伤，应直接报错且不改动任何行。"""
    first = unique_id("user")
    second = unique_id("user")
    _insert_user(db_client, first, _phone(first))
    _insert_user(db_client, second, _phone(second))

    with pytest.raises(ValueError):
        db_client.table("users").update({"remaining_tasks": 0}).execute()

    for uid in (first, second):
        rows = db_client.table("users").select("*").eq("id", uid).execute().data
        assert rows[0]["remaining_tasks"] == 10


def test_unfiltered_delete_is_rejected(db_client, unique_id):
    """无条件 delete 会清空全表，应直接报错且不删除任何行。"""
    first = unique_id("user")
    second = unique_id("user")
    _insert_user(db_client, first, _phone(first))
    _insert_user(db_client, second, _phone(second))

    with pytest.raises(ValueError):
        db_client.table("users").delete().execute()

    for uid in (first, second):
        rows = db_client.table("users").select("*").eq("id", uid).execute().data
        assert len(rows) == 1


def test_insert_execute_returns_row_and_does_not_duplicate(db_client, unique_id):
    """insert().execute() 返回已落库的行；重复 execute() 不产生重复行。"""
    uid = unique_id("user")

    result = _insert_user(db_client, uid, _phone(uid)).execute()
    assert result.count == 1
    assert result.data[0]["id"] == uid
    assert result.data[0]["remaining_tasks"] == 10

    # 同一个结果对象重复 execute 不得再次插入
    again = result.execute()
    assert again.data[0]["id"] == uid
    again.execute()

    rows = db_client.table("users").select("*").eq("id", uid).execute().data
    assert len(rows) == 1


def test_order_honours_requested_column(db_client, unique_id):
    """order(column) 必须按传入列排序，而不是恒按 created_at。"""
    user = unique_id("user")
    _insert_user(db_client, user, _phone(user))

    counts = [7, 2, 9, 4]
    for idx, count in enumerate(counts):
        job = unique_id("job")
        _insert_skill(
            db_client,
            user,
            job,
            skills_count=count,
            created_at=datetime(2024, 1, 1) + timedelta(days=idx),
        )

    desc_rows = (
        db_client.table("user_skills")
        .select("*")
        .eq("user_id", user)
        .order("skills_count", desc=True)
        .execute()
        .data
    )
    assert [row["skills_count"] for row in desc_rows] == [9, 7, 4, 2]

    asc_rows = (
        db_client.table("user_skills")
        .select("*")
        .eq("user_id", user)
        .order("skills_count")
        .execute()
        .data
    )
    assert [row["skills_count"] for row in asc_rows] == [2, 4, 7, 9]


def test_order_then_limit_truncates_after_sorting(db_client, unique_id):
    """order() 后 limit(n) 取排序后的前 n 条（与 Supabase 一致）。"""
    user = unique_id("user")
    _insert_user(db_client, user, _phone(user))

    created = [datetime(2024, 1, 1) + timedelta(days=idx) for idx in range(4)]
    jobs = []
    for idx, when in enumerate(created):
        job = unique_id("job")
        jobs.append(job)
        _insert_skill(db_client, user, job, skills_count=idx, created_at=when)

    latest_two = (
        db_client.table("user_skills")
        .select("*")
        .eq("user_id", user)
        .order("created_at", desc=True)
        .limit(2)
        .execute()
        .data
    )
    assert [row["job_id"] for row in latest_two] == [jobs[3], jobs[2]]

    earliest_three = (
        db_client.table("user_skills")
        .select("*")
        .eq("user_id", user)
        .order("created_at")
        .limit(3)
        .execute()
        .data
    )
    assert [row["job_id"] for row in earliest_three] == jobs[:3]

    # limit 不能影响其它查询：新 builder 仍返回全部行
    all_rows = (
        db_client.table("user_skills").select("*").eq("user_id", user).execute().data
    )
    assert len(all_rows) == 4
