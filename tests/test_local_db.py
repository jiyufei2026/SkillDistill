"""local_db（USE_LOCAL_DB=true 时的 SQLite 适配器）基础 CRUD 用例。"""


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

    db_client.table("users").eq("id", target).update({"remaining_tasks": 3})

    target_rows = db_client.table("users").select("*").eq("id", target).execute().data
    assert target_rows[0]["remaining_tasks"] == 3

    bystander_rows = db_client.table("users").select("*").eq("id", bystander).execute().data
    assert bystander_rows[0]["remaining_tasks"] == 10
