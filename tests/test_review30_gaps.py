"""#30 复审遗留的三个测试盲区。

- 启动期「DB 阶段失败就跳过磁盘恢复」的 guard（`_restore_on_startup`）；
- `_fetch_skill_row` 的列投影、`order('id', desc=True)` 与多行取 stopped
  （本地 SQLite 适配器忽略投影，必须用能记录链式调用的假 client）；
- 停止收尾补偿的顺序：先归还配额，再写 stopped 终态。
"""

import json
import types
import uuid


def _user_row(db_client, user_id):
    rows = db_client.table("users").select("*").eq("id", user_id).execute().data
    assert len(rows) == 1
    return rows[0]


def _remaining(db_client, user_id):
    return _user_row(db_client, user_id)["remaining_tasks"]


# ---------------------------------------------------------------------------
# 1. 启动期 guard：DB 阶段失败（None）不得进入磁盘恢复
# ---------------------------------------------------------------------------

def test_startup_restore_skips_disk_when_db_failed(app_module, monkeypatch, tmp_path):
    """DB 返回 None 时不扫盘、不建 job；同一份产物喂空映射时必须能恢复。"""
    job_id = f"startup-none-{uuid.uuid4()}"
    output_dir = tmp_path / job_id
    output_dir.mkdir()
    (output_dir / "metadata.json").write_text(
        json.dumps({"source": "book.pdf", "total_skills": 2, "user_id": "user-startup"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(app_module, "OUTPUT_FOLDER", tmp_path)

    calls = []
    real_restore = app_module.restore_jobs_from_disk

    def spy(db_rows=None):
        calls.append(db_rows)
        return real_restore(db_rows)

    monkeypatch.setattr(app_module, "restore_jobs_from_disk", spy)

    try:
        assert app_module._restore_on_startup(None) is False
        assert calls == [], "DB 阶段失败时不得进入磁盘恢复"
        assert app_module.job_store.contains(job_id) is False, "DB 失败时不得按 completed 建 job"

        # 对照：同样一份磁盘产物，喂空映射就该被恢复，证明上面的断言不是空转
        assert app_module._restore_on_startup({}) is True
        assert calls == [{}]
        job = app_module.job_store.get(job_id)
        assert job is not None and job["status"] == "completed"
        assert job["user_id"] == "user-startup"
    finally:
        app_module.job_store.delete(job_id)


# ---------------------------------------------------------------------------
# 2. `_fetch_skill_row` 的投影 / 排序 / 多行 stopped
# ---------------------------------------------------------------------------

class _RecordingTable:
    """记录 select/eq/order 链式参数，并按固定行集合返回。"""

    def __init__(self, rows, log):
        self._rows = rows
        self._log = log

    def select(self, columns=None):
        self._log.append(("select", columns))
        return self

    def eq(self, column, value):
        self._log.append(("eq", column, value))
        return self

    def order(self, column, desc=False):
        self._log.append(("order", column, desc))
        return self

    def execute(self):
        return types.SimpleNamespace(data=[dict(row) for row in self._rows])


class _RecordingClient:
    def __init__(self, rows, log):
        self._rows = rows
        self._log = log

    def table(self, name):
        self._log.append(("table", name))
        return _RecordingTable(self._rows, self._log)


def test_fetch_skill_row_projects_status_and_prefers_stopped(app_module, monkeypatch):
    """投影必须带 status、必须按 id 倒序、两行时返回 stopped。"""
    job_id = f"fetch-multi-{uuid.uuid4()}"
    rows = [
        {"user_id": "user-1", "pdf_name": "book.pdf", "status": "completed"},
        {"user_id": "user-1", "pdf_name": "book.pdf", "status": "stopped"},
    ]
    log = []
    monkeypatch.setattr(
        app_module, "get_supabase_client", lambda **kwargs: _RecordingClient(rows, log)
    )

    row = app_module._fetch_skill_row(job_id)

    assert row is not None
    assert row["status"] == "stopped", "多行时必须优先取 stopped，否则 stopped 会被复活"

    assert ("table", "user_skills") in log
    selects = [entry for entry in log if entry[0] == "select"]
    assert len(selects) == 1
    projected = [column.strip() for column in (selects[0][1] or "").split(",")]
    assert "status" in projected, "投影漏掉 status 后多行判定就没有依据"
    assert ("order", "id", True) in log, "必须按 id 倒序，保证取到最新一行"
    assert ("eq", "job_id", job_id) in log


# ---------------------------------------------------------------------------
# 3. 停止收尾补偿的顺序：先归还、后写 stopped
# ---------------------------------------------------------------------------

def test_rollback_refunds_before_writing_stopped(app_module, db_client, dev_login, monkeypatch):
    """persist 失败时，写库之前余额就必须已经复原。"""
    _token, user = dev_login()
    user_id = user["id"]
    job_id = f"rollback-order-{uuid.uuid4()}"

    assert app_module._reserve_quota(job_id, user)[0] is True
    assert _remaining(db_client, user_id) == 9
    assert app_module.job_store.create(job_id, {
        "status": "stopped", "filename": "book.pdf", "user_id": user_id,
    })

    observed = {}

    def failing_persist(target_job_id, job):
        # 顺序颠倒（先写 stopped 再归还）时，这里读到的仍是预占后的 9
        observed["remaining"] = _remaining(db_client, user_id)
        observed["reserved"] = target_job_id in app_module._quota_reservations
        observed["job"] = dict(job or {})
        return False

    monkeypatch.setattr(app_module, "_persist_stopped_skill", failing_persist)

    try:
        app_module._rollback_after_cancel(
            db_client, job_id, user_id, True, app_module.job_store.get(job_id)
        )
    finally:
        app_module.job_store.delete(job_id)
        with app_module._QUOTA_LOCK:
            app_module._quota_reservations.clear()
        app_module._QUOTA_LEDGER_FILE.unlink(missing_ok=True)

    assert observed, "stopped 收尾必须调用 persist"
    assert observed["job"]["status"] == "stopped"
    assert observed["remaining"] == 10, "写 stopped 之前余额必须已经归还"
    assert observed["reserved"] is False, "写 stopped 时预占必须已出表"
    assert _remaining(db_client, user_id) == 10
