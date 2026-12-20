"""失败任务必须落库（阶段 3 P0 / T1-A 写入侧）。

结论级覆盖：

- 0 技能失败：`user_skills` 落一行 `status='failed'`，带 `failure_reason` 与可读文案，
  `/api/status` 返回 200 `failed` 且不给 `download_url`，配额归还且不计次；
- 通用异常失败：同样落 failed 行，`failure_reason=processing_error`；
- 落库本身失败（DB 抛错）不能把任务再打挂：终态仍是 failed，配额照常归还。

恢复侧（重启后按 failed 行还原状态）属 T1-B，本文件不覆盖。
"""

import io
import json
import time

import pytest


@pytest.fixture(autouse=True)
def _clean_quota_state(app_module):
    """预占登记表 + 落盘台账是模块级状态，用例间必须清空。"""
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
    app_module._QUOTA_LEDGER_FILE.unlink(missing_ok=True)
    yield
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
    app_module._QUOTA_LEDGER_FILE.unlink(missing_ok=True)


def _blank_pdf(pages=3):
    """只画空白页：模拟无文本层 PDF（pdfplumber 提取不到任何文本）。"""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for _ in range(pages):
        c.showPage()
    c.save()
    return buf.getvalue()


def _upload(client, headers, pdf_bytes, filename):
    return client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(pdf_bytes), filename), "language": "en"},
        content_type="multipart/form-data",
    )


def _wait_terminal(client, job_id, headers, timeout=120):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        resp = client.get(f"/api/status/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        status = resp.get_json()
        if status["status"] in ("completed", "failed", "stopped"):
            return status
        time.sleep(0.05)
    raise AssertionError(f"任务未在 {timeout}s 内结束: {status}")


def _wait_skill_row(db_client, job_id, timeout=10):
    """终态发布与落库之间有毫秒级窗口，轮询到行出现（或超时返回空）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = (
            db_client.table("user_skills")
            .select("*")
            .eq("job_id", job_id)
            .execute()
            .data
        )
        if rows:
            return rows
        time.sleep(0.02)
    return []


def _user_row(db_client, user_id):
    rows = db_client.table("users").select("*").eq("id", user_id).execute().data
    assert len(rows) == 1
    return rows[0]


def _failure_payload(row):
    """failed 行的失败归因（落在 skills_data JSON，不新增列）。"""
    data = row.get("skills_data")
    if isinstance(data, str):
        data = json.loads(data)
    assert isinstance(data, dict), f"failed 行缺少失败归因: {row}"
    return data


def _assert_failed_row(row, job_id, user_id, expected_reason):
    assert row["job_id"] == job_id
    assert row["user_id"] == user_id, "失败行必须保留 owner"
    assert row["status"] == "failed"
    assert row["skills_count"] == 0
    payload = _failure_payload(row)
    assert payload.get("failure_reason") == expected_reason
    assert payload.get("failure_message"), "failure_reason 之外还要有可读文案"
    assert expected_reason, "failure_reason 不能为空"


def _assert_listed_failed(client, headers, job_id):
    body = client.get("/api/user/skills", headers=headers).get_json()
    matched = [s for s in body["skills"] if s.get("job_id") == job_id]
    assert matched, "失败任务必须出现在技能列表里"
    assert matched[0]["status"] == "failed"
    assert "zip_storage_key" not in matched[0]


def test_empty_skills_failure_persists_failed_row(
    client, app_module, dev_login, db_client
):
    """0 技能失败：落 failed 行（带 reason），列表可见，不可下载，配额不变。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    resp = _upload(client, headers, _blank_pdf(), "scanned.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    job_id = body["job_id"]
    assert body["remaining_tasks"] == 9, "上传时应先预占一次配额"

    try:
        status = _wait_terminal(client, job_id, headers)
        assert status["status"] == "failed", status
        assert status["reason"] == app_module.EMPTY_SKILLS_REASON_NO_TEXT
        assert "download_url" not in status

        rows = _wait_skill_row(db_client, job_id)
        assert len(rows) == 1, "失败任务必须落一行 user_skills"
        _assert_failed_row(
            rows[0], job_id, user["id"], app_module.EMPTY_SKILLS_REASON_NO_TEXT
        )

        _assert_listed_failed(client, headers, job_id)

        # 不可下载
        assert client.get(f"/download/{job_id}", headers=headers).status_code == 400

        # 配额归位：不计次、余额复原
        user_row = _user_row(db_client, user["id"])
        assert user_row["remaining_tasks"] == 10
        assert user_row["total_tasks_used"] == 0
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_exception_failure_persists_failed_row(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch
):
    """通用异常失败：同样落 failed 行，reason=processing_error，配额不变。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    class _Exploding:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(app_module, "PDF2SkillsPipeline", _Exploding)

    resp = _upload(client, headers, small_pdf, "boom.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        status = _wait_terminal(client, job_id, headers)
        assert status["status"] == "failed", status
        assert status["reason"] == app_module.FAILURE_REASON_PROCESSING_ERROR
        assert status["error"] == app_module.PUBLIC_ERROR_MESSAGE
        assert "download_url" not in status

        rows = _wait_skill_row(db_client, job_id)
        assert len(rows) == 1, "异常失败也必须落库"
        _assert_failed_row(
            rows[0], job_id, user["id"], app_module.FAILURE_REASON_PROCESSING_ERROR
        )

        _assert_listed_failed(client, headers, job_id)

        assert client.get(f"/download/{job_id}", headers=headers).status_code == 400

        user_row = _user_row(db_client, user["id"])
        assert user_row["remaining_tasks"] == 10
        assert user_row["total_tasks_used"] == 0
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_failed_row_write_error_keeps_job_failed(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch
):
    """写 failed 行本身失败：任务照样是 failed 终态，配额照常归还。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    real_client = app_module.get_supabase_client

    class _BrokenUserSkills:
        """只让 user_skills 的写操作失败，配额与其它表照常。"""

        def __init__(self, real):
            self._real = real

        def select(self, *args, **kwargs):
            return self._real.table("user_skills").select(*args, **kwargs)

        def update(self, *args, **kwargs):
            raise RuntimeError("user_skills update down")

        def insert(self, *args, **kwargs):
            raise RuntimeError("user_skills insert down")

    class _BrokenSkillsClient:
        def __init__(self, real):
            self._real = real

        def table(self, name):
            if name == "user_skills":
                return _BrokenUserSkills(self._real)
            return self._real.table(name)

        def __getattr__(self, item):
            return getattr(self._real, item)

    def flaky_client(*args, **kwargs):
        return _BrokenSkillsClient(real_client(*args, **kwargs))

    class _Exploding:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(app_module, "get_supabase_client", flaky_client)
    monkeypatch.setattr(app_module, "PDF2SkillsPipeline", _Exploding)

    resp = _upload(client, headers, small_pdf, "db-down.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        status = _wait_terminal(client, job_id, headers)
        assert status["status"] == "failed", "写库失败不能把任务再打挂"
        assert "download_url" not in status

        # 行确实没写进去（不是被异常吞掉的假成功）
        rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        assert rows == []

        user_row = _user_row(db_client, user["id"])
        assert user_row["remaining_tasks"] == 10
        assert user_row["total_tasks_used"] == 0
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)
