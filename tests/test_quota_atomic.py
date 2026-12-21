"""配额原子化用例（审计 R7 / 阶段 5）。

结论级覆盖：
- 并发不超发：N 个线程抢 K 个余额，恰好 K 次成功，余额落在 0 且不为负；
- 缓存陈旧不放大：token / active_tokens 里的旧余额不参与放行判断；
- 失败、停止、删除归还预占（幂等），成功才累加 total_tasks_used；
- 管理员不扣配额，-1（无限）语义保持。
"""

import io
import json
import os
import subprocess
import threading
import time
import types
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean_quota_reservations(app_module):
    """预占登记表是模块级内存状态 + 落盘台账，用例间必须都清空。"""
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
        app_module._quota_committed.clear()
    app_module._QUOTA_LEDGER_FILE.unlink(missing_ok=True)
    yield
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
        app_module._quota_committed.clear()
    app_module._QUOTA_LEDGER_FILE.unlink(missing_ok=True)


def _ledger(app_module):
    if not app_module._QUOTA_LEDGER_FILE.exists():
        return {}
    raw = json.loads(app_module._QUOTA_LEDGER_FILE.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("reservations"), dict):
        return raw["reservations"]
    return raw


def _committed_ledger(app_module):
    if not app_module._QUOTA_LEDGER_FILE.exists():
        return set()
    raw = json.loads(app_module._QUOTA_LEDGER_FILE.read_text(encoding="utf-8"))
    entries = raw.get("committed") if isinstance(raw, dict) else None
    return set(entries) if isinstance(entries, list) else set()


def _git_status(repo_root):
    result = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_quota_ledger_follows_local_data_dir_and_is_gitignored(app_module, dev_login):
    """台账含明文 user_id（手机号），落盘位置必须跟随 LOCAL_DATA_DIR 且被 git 忽略。"""
    # 路径约定与本地 DB / 本地存储一致：LOCAL_DATA_DIR 优先，未设置时退回 data/
    assert app_module._QUOTA_LEDGER_FILE == (
        Path(os.environ["LOCAL_DATA_DIR"]) / "quota_reservations.json"
    ).resolve()
    # 导入期即定型为绝对路径：不能等到调用时再按当时 cwd 解析
    assert app_module._QUOTA_LEDGER_FILE.is_absolute()

    ignored = subprocess.run(
        ["git", "check-ignore", "-v", "data/quota_reservations.json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert ignored.returncode == 0, f"data/ 未被忽略: {ignored.stderr}"
    assert "data/" in ignored.stdout

    # 历史遗留的密钥文件同样不应入库
    key_ignored = subprocess.run(
        ["git", "check-ignore", "-q", "data/.secret_key"],
        cwd=REPO_ROOT,
    )
    assert key_ignored.returncode == 0


def test_quota_ledger_does_not_dirty_worktree(app_module, dev_login, monkeypatch):
    """台账落到仓库 data/ 下时也不能让工作树变脏（data/ 必须被忽略）。

    默认路径跟随 LOCAL_DATA_DIR（tmp），那样断言"工作树不变"是空转；这里显式把
    台账指到仓库内的 data/，让"漏掉 .gitignore 的 data/"这种变异真的能打红。
    """
    _token, user = dev_login()
    repo_data_dir = REPO_ROOT / "data"
    repo_ledger = repo_data_dir / "quota_reservations.json"
    dir_existed = repo_data_dir.exists()

    monkeypatch.setattr(app_module, "_QUOTA_LEDGER_FILE", repo_ledger)
    before = _git_status(REPO_ROOT)

    job_id = f"quota-gitignore-{uuid.uuid4()}"
    try:
        assert app_module._reserve_quota(job_id, user)[0] is True
        # 先证明台账确实写进了仓库目录，否则这条用例又变成空转
        assert repo_ledger.exists(), "台账没有写到仓库 data/ 下，用例无效"
        assert _ledger(app_module).get(job_id) == user["id"], "台账应保留真实 id（归还时要用）"

        assert app_module._refund_quota(job_id) is True
        assert _git_status(REPO_ROOT) == before, "台账不该出现在 git status 里"
    finally:
        repo_ledger.unlink(missing_ok=True)
        if not dir_existed:
            try:
                repo_data_dir.rmdir()
            except OSError:
                pass


def _user_row(db_client, user_id):
    rows = db_client.table("users").select("*").eq("id", user_id).execute().data
    assert len(rows) == 1
    return rows[0]


def _set_remaining(db_client, user_id, value):
    db_client.table("users").update({"remaining_tasks": value}).eq("id", user_id).execute()


def _upload(client, headers, pdf_bytes, filename="quota.pdf"):
    return client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(pdf_bytes), filename), "language": "en"},
        content_type="multipart/form-data",
    )


def _wait_terminal(client, job_id, headers, timeout=60):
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


# ---------------------------------------------------------------------------
# 存储层：单条条件 UPDATE
# ---------------------------------------------------------------------------

def test_local_store_consume_is_atomic(app_module, db_client, dev_login):
    """20 个线程抢 5 个余额：恰好 5 次成功，余额 0 且不为负。

    每个线程各自创建客户端（与每个请求一个 DB 客户端一致），
    直接打存储层的原子方法，不经过 Flask。
    """
    _token, user = dev_login()
    user_id = user["id"]
    _set_remaining(db_client, user_id, 5)

    results = []
    results_lock = threading.Lock()

    def worker():
        client = app_module.get_supabase_client(use_service_role=True)
        value = app_module._consume_quota(client, user_id)
        with results_lock:
            results.append(value)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    granted = sorted(value for value in results if value is not None)
    assert len(granted) == 5, f"应恰好放行 5 次，实际 {granted}"
    # 每次扣减都基于前一次的结果，说明没有丢更新
    assert granted == [0, 1, 2, 3, 4]
    assert _user_row(db_client, user_id)["remaining_tasks"] == 0


def test_local_store_consume_never_goes_negative(app_module, db_client, dev_login):
    """余额为 0 时不再放行，余额停在 0。"""
    _token, user = dev_login()
    client = app_module.get_supabase_client(use_service_role=True)
    _set_remaining(db_client, user["id"], 0)

    assert app_module._consume_quota(client, user["id"]) is None
    assert app_module._consume_quota(client, user["id"]) is None
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 0


# ---------------------------------------------------------------------------
# 上传入口：并发不超发
# ---------------------------------------------------------------------------

def test_concurrent_uploads_admit_exactly_balance(
    flask_app, app_module, dev_login, small_pdf, db_client, monkeypatch
):
    """20 个并发上传抢 5 个余额：5 个 200、15 个 403，余额落在 0。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    _set_remaining(db_client, user["id"], 5)

    admitted = []
    admitted_lock = threading.Lock()

    def fake_process(job_id, *args, **kwargs):
        # 不跑真实管线：本用例只验证入口的预占是否超发
        with admitted_lock:
            admitted.append(job_id)

    monkeypatch.setattr(app_module, "process_pdf", fake_process)

    barrier = threading.Barrier(20)

    def upload():
        with flask_app.test_client() as thread_client:
            barrier.wait(30)
            return _upload(thread_client, headers, small_pdf, f"race-{uuid.uuid4().hex}.pdf").status_code

    try:
        with ThreadPoolExecutor(max_workers=20) as pool:
            statuses = list(pool.map(lambda _: upload(), range(20)))

        assert statuses.count(200) == 5, f"应恰好放行 5 个上传，实际 {statuses}"
        assert statuses.count(403) == 15, f"余额用尽应返回 403，实际 {statuses}"
        assert _user_row(db_client, user["id"])["remaining_tasks"] == 0
        # 放行的任务各自登记了一次预占，没放行的不登记
        assert len(admitted) == 5
    finally:
        for job_id in admitted:
            app_module.job_store.delete(job_id)


# ---------------------------------------------------------------------------
# 缓存陈旧：放行只看条件更新结果
# ---------------------------------------------------------------------------

def test_stale_cached_balance_cannot_admit(app_module, db_client, dev_login):
    """token 里带着旧余额（10）也不能把余额已用完的用户放进来。"""
    _token, user = dev_login()
    _set_remaining(db_client, user["id"], 0)

    stale_info = dict(user, remaining_tasks=10)
    reserved, remaining = app_module._reserve_quota(f"stale-{uuid.uuid4()}", stale_info)

    assert reserved is False
    assert remaining == 0
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 0


def test_stale_cached_balance_cannot_block(app_module, db_client, dev_login):
    """反过来也成立：旧余额写 0 但库里还有 1 次，仍应放行。"""
    _token, user = dev_login()
    _set_remaining(db_client, user["id"], 1)

    stale_info = dict(user, remaining_tasks=0)
    job_id = f"stale-{uuid.uuid4()}"
    reserved, remaining = app_module._reserve_quota(job_id, stale_info)

    assert reserved is True
    assert remaining == 0
    assert app_module._refund_quota(job_id) is True
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 1


def test_upload_rejects_when_db_balance_exhausted(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch
):
    """active_tokens 里的旧余额不能绕过上传入口的 403。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    _set_remaining(db_client, user["id"], 0)
    app_module.active_tokens.setdefault(token, dict(user))["remaining_tasks"] = 10
    monkeypatch.setattr(app_module, "process_pdf", lambda *args, **kwargs: None)

    resp = _upload(client, headers, small_pdf)

    assert resp.status_code == 403
    body = resp.get_json()
    assert body["remaining_tasks"] == 0
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 0


# ---------------------------------------------------------------------------
# 结算：成功计次、失败/停止/删除归还
# ---------------------------------------------------------------------------

def test_commit_counts_usage_once(app_module, db_client, dev_login):
    """成功终态把预占转成已使用；重复结算或事后归还都无效。"""
    _token, user = dev_login()
    job_id = f"quota-commit-{uuid.uuid4()}"

    reserved, remaining = app_module._reserve_quota(job_id, user)
    assert reserved is True and remaining == 9
    assert _ledger(app_module).get(job_id) == user["id"]

    assert app_module._commit_quota(job_id) is True
    row = _user_row(db_client, user["id"])
    assert row["remaining_tasks"] == 9
    assert row["total_tasks_used"] == 1
    # 已结算即出账：重启恢复也不能再把它当成残留在途任务
    assert _ledger(app_module) == {}

    # 已计次：再 commit 幂等返回成功、再 refund 不归还，余额都不变
    assert job_id in _committed_ledger(app_module)
    assert app_module._commit_quota(job_id) is True
    assert app_module._refund_quota(job_id) is False
    row = _user_row(db_client, user["id"])
    assert row["remaining_tasks"] == 9
    assert row["total_tasks_used"] == 1


def test_commit_retries_after_transient_failure_and_counts_once(
    app_module, db_client, dev_login, monkeypatch
):
    """计次瞬时抛错：退避重试成功，最终恰好计次 1 次且台账清空。"""
    monkeypatch.setattr(app_module, "_QUOTA_COMMIT_BACKOFF_SECONDS", 0)
    _token, user = dev_login()
    job_id = f"quota-commit-retry-{uuid.uuid4()}"
    assert app_module._reserve_quota(job_id, user)[0] is True

    real_record = app_module._record_task_used
    calls = {"n": 0}

    def flaky_record(client, user_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient db blip")
        return real_record(client, user_id)

    monkeypatch.setattr(app_module, "_record_task_used", flaky_record)

    assert app_module._commit_quota(job_id) is True
    assert calls["n"] == 2, "应在首次失败后重试一次"
    row = _user_row(db_client, user["id"])
    assert row["total_tasks_used"] == 1
    assert row["remaining_tasks"] == 9
    assert app_module._quota_reservations.get(job_id) is None
    assert _ledger(app_module) == {}

    # 不会重复计次：再次结算幂等成功、重启恢复不归还
    assert app_module._commit_quota(job_id) is True
    assert app_module.restore_quota_reservations() == 0
    assert _user_row(db_client, user["id"])["total_tasks_used"] == 1


def test_commit_exhausted_restores_ledger_for_restart_refund(
    app_module, db_client, dev_login, monkeypatch
):
    """计次持续失败：不计次，条目回填内存表与台账，重启归还逻辑可接管。"""
    monkeypatch.setattr(app_module, "_QUOTA_COMMIT_BACKOFF_SECONDS", 0)
    _token, user = dev_login()
    job_id = f"quota-commit-exhaust-{uuid.uuid4()}"
    assert app_module._reserve_quota(job_id, user)[0] is True
    assert _ledger(app_module).get(job_id) == user["id"]

    calls = {"n": 0}

    def always_fail(client, user_id):
        calls["n"] += 1
        if calls["n"] > app_module._QUOTA_COMMIT_ATTEMPTS + 1:
            raise SystemExit("retry loop is unbounded")  # 变异成无上限时快速失败
        raise RuntimeError("db down")

    monkeypatch.setattr(app_module, "_record_task_used", always_fail)

    assert app_module._commit_quota(job_id) is False
    assert calls["n"] == app_module._QUOTA_COMMIT_ATTEMPTS, "应有有限次重试"
    row = _user_row(db_client, user["id"])
    assert row["total_tasks_used"] == 0
    assert row["remaining_tasks"] == 9
    assert app_module._quota_reservations.get(job_id) == user["id"]
    assert _ledger(app_module).get(job_id) == user["id"], "台账必须仍持有该条目"
    assert job_id not in _committed_ledger(app_module)

    # 模拟进程重启：内存表清空，只剩磁盘台账，恢复逻辑能归还预占
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
        app_module._quota_committed.clear()
    assert app_module.restore_quota_reservations() == 1
    row = _user_row(db_client, user["id"])
    assert row["remaining_tasks"] == 10
    assert row["total_tasks_used"] == 0
    assert _ledger(app_module) == {}


def test_commit_write_success_then_raise_does_not_double_count(
    app_module, db_client, dev_login, monkeypatch
):
    """写库成功但外层抛错（响应丢失）：重试命中幂等键，total 只加 1。"""
    monkeypatch.setattr(app_module, "_QUOTA_COMMIT_BACKOFF_SECONDS", 0)
    _token, user = dev_login()
    job_id = f"quota-commit-lost-response-{uuid.uuid4()}"
    assert app_module._reserve_quota(job_id, user)[0] is True

    real_record = app_module._record_task_used
    calls = {"n": 0}

    def write_then_raise(client, user_id):
        calls["n"] += 1
        if calls["n"] > app_module._QUOTA_COMMIT_ATTEMPTS + 1:
            raise SystemExit("retry loop is unbounded")
        result = real_record(client, user_id)
        if calls["n"] == 1:
            raise RuntimeError("response lost after commit")
        return result

    monkeypatch.setattr(app_module, "_record_task_used", write_then_raise)

    assert app_module._commit_quota(job_id) is True
    assert calls["n"] >= 2, "抛错后应进入重试"
    row = _user_row(db_client, user["id"])
    assert row["total_tasks_used"] == 1, "重试不得重复计次"
    assert row["remaining_tasks"] == 9
    assert app_module._quota_reservations.get(job_id) is None
    assert _ledger(app_module) == {}
    assert job_id in _committed_ledger(app_module)

    # 幂等入口：再次结算直接成功且不重复写库
    assert app_module._commit_quota(job_id) is True
    assert _user_row(db_client, user["id"])["total_tasks_used"] == 1


def test_commit_baseline_unavailable_rereads_before_write(
    app_module, db_client, dev_login, monkeypatch
):
    """写前基线首读缺失：补读后再写，写成功抛错也不重复计次。"""
    monkeypatch.setattr(app_module, "_QUOTA_COMMIT_BACKOFF_SECONDS", 0)
    _token, user = dev_login()
    job_id = f"quota-commit-no-baseline-{uuid.uuid4()}"
    assert app_module._reserve_quota(job_id, user)[0] is True

    real_read = app_module._read_total_tasks_used
    reads = {"n": 0}

    def first_read_missing(client, user_id):
        reads["n"] += 1
        return None if reads["n"] == 1 else real_read(client, user_id)

    real_raw = app_module._record_task_used_raw
    calls = {"n": 0}

    def write_then_raise(client, user_id):
        calls["n"] += 1
        if calls["n"] > app_module._QUOTA_COMMIT_ATTEMPTS + 1:
            raise SystemExit("retry loop is unbounded")
        result = real_raw(client, user_id)
        if calls["n"] == 1:
            raise RuntimeError("response lost after commit")
        return result

    monkeypatch.setattr(app_module, "_read_total_tasks_used", first_read_missing)
    monkeypatch.setattr(app_module, "_record_task_used_raw", write_then_raise)

    assert app_module._commit_quota(job_id) is True
    assert reads["n"] >= 2, "首读缺失应补读基线"
    row = _user_row(db_client, user["id"])
    assert row["total_tasks_used"] == 1
    assert row["remaining_tasks"] == 9
    assert job_id in _committed_ledger(app_module)


def test_commit_written_then_errors_never_refunds(
    app_module, db_client, dev_login, monkeypatch
):
    """写库已成功但后续重试全失败：不得回填预占（不能既计次又归还）。"""
    monkeypatch.setattr(app_module, "_QUOTA_COMMIT_BACKOFF_SECONDS", 0)
    _token, user = dev_login()
    job_id = f"quota-commit-written-then-fail-{uuid.uuid4()}"
    assert app_module._reserve_quota(job_id, user)[0] is True

    real_record = app_module._record_task_used
    calls = {"n": 0}

    def write_once_then_fail(client, user_id):
        calls["n"] += 1
        if calls["n"] > app_module._QUOTA_COMMIT_ATTEMPTS + 1:
            raise SystemExit("retry loop is unbounded")
        if calls["n"] == 1:
            real_record(client, user_id)  # 首次真实写库成功
        raise RuntimeError("all retries fail after first commit")

    monkeypatch.setattr(app_module, "_record_task_used", write_once_then_fail)

    assert app_module._commit_quota(job_id) is True
    assert calls["n"] == app_module._QUOTA_COMMIT_ATTEMPTS
    row = _user_row(db_client, user["id"])
    assert row["total_tasks_used"] == 1
    assert row["remaining_tasks"] == 9
    assert app_module._quota_reservations.get(job_id) is None
    assert _ledger(app_module) == {}, "已计次不得回填预占"
    assert job_id in _committed_ledger(app_module)

    # 模拟重启：已计次条目不会被归还逻辑退费，也不允许事后归还
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
        app_module._quota_committed.clear()
    assert app_module.restore_quota_reservations() == 0
    assert app_module._refund_quota(job_id) is False
    row = _user_row(db_client, user["id"])
    assert row["remaining_tasks"] == 9
    assert row["total_tasks_used"] == 1


def _seed_committed_ledger(app_module, entries):
    """直接写一份含 committed 的台账，模拟上一进程留下的磁盘状态。"""
    app_module._QUOTA_LEDGER_FILE.write_text(
        json.dumps({"reservations": {}, "committed": entries}),
        encoding="utf-8",
    )


def test_committed_order_survives_restart_and_trims_oldest(app_module, monkeypatch):
    """重启加载保留落盘顺序；超限裁剪与写入时一致，丢最旧、留最新。"""
    monkeypatch.setattr(app_module, "_QUOTA_COMMITTED_LIMIT", 3)
    _seed_committed_ledger(app_module, ["old", "a", "b", "c"])

    assert app_module._load_quota_committed() == ["a", "b", "c"]

    # 模拟重启：内存清空，从台账恢复
    with app_module._QUOTA_LOCK:
        app_module._quota_committed.clear()
    assert app_module.restore_quota_reservations() == 0
    assert list(app_module._quota_committed) == ["a", "b", "c"]
    assert json.loads(app_module._QUOTA_LEDGER_FILE.read_text(encoding="utf-8"))[
        "committed"
    ] == ["a", "b", "c"]

    # 恢复后再写入：仍按最旧优先裁剪，顺序不乱
    app_module._mark_quota_committed("d")
    assert list(app_module._quota_committed) == ["b", "c", "d"]
    assert json.loads(app_module._QUOTA_LEDGER_FILE.read_text(encoding="utf-8"))[
        "committed"
    ] == ["b", "c", "d"]


def test_committed_duplicate_keeps_last_occurrence_position(app_module):
    """台账里同一 job_id 重复出现：去重保留最后一次出现的位置，而不是首次。

    `_mark_quota_committed` 对重复 job_id 幂等不刷新位置，但旧台账可能带重复项；
    加载时按「最后一次出现」重排，裁剪顺序才与后续写入一致。变异成先出现优先时
    结果会变成 ["a", "b", "c"]，本用例应红。
    """
    _seed_committed_ledger(app_module, ["a", "b", "a", "c", "b"])

    assert app_module._load_quota_committed() == ["a", "c", "b"]


def test_committed_ledger_over_limit_trimmed_on_load(app_module):
    """旧台账超过上限时加载阶段即裁剪，保留最后写入的 1000 条。"""
    limit = app_module._QUOTA_COMMITTED_LIMIT
    entries = [f"job-{i:04d}" for i in range(limit + 5)]
    _seed_committed_ledger(app_module, entries)

    assert app_module._load_quota_committed() == entries[-limit:]

    with app_module._QUOTA_LOCK:
        app_module._quota_committed.clear()
    assert app_module.restore_quota_reservations() == 0
    assert len(app_module._quota_committed) == limit
    assert list(app_module._quota_committed) == entries[-limit:]
    assert json.loads(app_module._QUOTA_LEDGER_FILE.read_text(encoding="utf-8"))[
        "committed"
    ] == entries[-limit:]


def test_committed_idempotency_survives_restart(app_module, db_client, dev_login):
    """重启加载后已计次仍幂等不重复写库；未计次 job 仍会写库。"""
    _token, user = dev_login()
    done_job = f"quota-restart-idem-{uuid.uuid4()}"
    assert app_module._reserve_quota(done_job, user)[0] is True
    assert app_module._commit_quota(done_job) is True
    assert _user_row(db_client, user["id"])["total_tasks_used"] == 1

    # 模拟重启：内存清空，只剩磁盘台账
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
        app_module._quota_committed.clear()
    assert app_module.restore_quota_reservations() == 0
    assert done_job in app_module._quota_committed

    assert app_module._commit_quota(done_job) is True
    assert app_module._refund_quota(done_job) is False
    assert _user_row(db_client, user["id"])["total_tasks_used"] == 1

    fresh_job = f"quota-restart-fresh-{uuid.uuid4()}"
    assert app_module._reserve_quota(fresh_job, user)[0] is True
    assert app_module._commit_quota(fresh_job) is True
    row = _user_row(db_client, user["id"])
    assert row["total_tasks_used"] == 2
    assert row["remaining_tasks"] == 8
    assert fresh_job in app_module._quota_committed


@pytest.fixture
def slow_release(app_module, monkeypatch):
    """把归还写库放慢，把「终态已可见 / 归还未落库」的毫秒窗口放大到必然命中。

    生产窗口只有一次 fsync + 条件更新的量级（CI 上偶发被轮询撞上）；用例里放慢
    到 0.4s，只要归还排在终态发布之后，轮询到终态那一刻读到的余额必然是 9。
    """
    real_release = app_module._release_quota

    def _slow(client, user_id):
        time.sleep(0.4)
        return real_release(client, user_id)

    monkeypatch.setattr(app_module, "_release_quota", _slow)


def _assert_settled_on_terminal(app_module, db_client, user, job_id, status):
    """终态可见时配额必须已经结清：余额复原、未计次、预占出表且台账清空。"""
    assert status["status"] == "failed", status
    row = _user_row(db_client, user["id"])
    assert row["remaining_tasks"] == 10, "终态已可见，但配额还没归还"
    assert row["total_tasks_used"] == 0
    assert job_id not in app_module._quota_reservations
    assert _ledger(app_module) == {}


def test_empty_skills_terminal_visible_only_after_refund(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch, slow_release
):
    """0 技能判失败：归还必须早于 failed 终态发布。

    回归 CI run 50436095836 的偶发失败：任务已 failed、产物已清理，余额仍是 9。
    """
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    class _EmptyPipeline:
        def __init__(self, *args, **kwargs):
            self.output_dir = None

        def run(self):
            return {"stages": {"extract": {"chapters": 1}}, "skills": []}

    monkeypatch.setattr(app_module, "PDF2SkillsPipeline", _EmptyPipeline)

    resp = _upload(client, headers, small_pdf, "race-empty.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    job_id = body["job_id"]
    assert body["remaining_tasks"] == 9

    try:
        status = _wait_terminal(client, job_id, headers)
        _assert_settled_on_terminal(app_module, db_client, user, job_id, status)
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_exception_failure_terminal_visible_only_after_refund(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch, slow_release
):
    """异常收尾同样先归还再发布 failed：任何失败入口都不能留下未结清的余额。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    class _Exploding:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(app_module, "PDF2SkillsPipeline", _Exploding)

    resp = _upload(client, headers, small_pdf, "race-error.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        status = _wait_terminal(client, job_id, headers)
        _assert_settled_on_terminal(app_module, db_client, user, job_id, status)
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_restart_refunds_leftover_reservations(app_module, db_client, dev_login):
    """重启（内存表丢失）后必须能从台账把在途预占归还，否则「扣了不还」。"""
    _token, user = dev_login()
    job_id = f"quota-restart-{uuid.uuid4()}"

    assert app_module._reserve_quota(job_id, user)[0] is True
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 9
    # 内存表不是唯一线索：台账必须已落盘
    assert _ledger(app_module).get(job_id) == user["id"]

    # 模拟进程重启：内存表清空，只剩磁盘台账
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()

    assert app_module.restore_quota_reservations() == 1
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 10
    # 归还即清账：二次恢复不能重复归还
    assert app_module.restore_quota_reservations() == 0
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 10
    assert _ledger(app_module) == {}


def test_refund_failure_keeps_reservation_in_ledger(app_module, db_client, dev_login, monkeypatch):
    """归还写库失败时预占必须回填空表并落盘，否则这条预占彻底丢失。"""
    _token, user = dev_login()
    job_id = f"quota-refund-retry-{uuid.uuid4()}"
    assert app_module._reserve_quota(job_id, user)[0] is True

    state = {"fail": True}
    real_release = app_module._release_quota

    def flaky_release(client, user_id):
        if state["fail"]:
            raise RuntimeError("db down")
        return real_release(client, user_id)

    monkeypatch.setattr(app_module, "_release_quota", flaky_release)

    assert app_module._refund_quota(job_id) is False
    assert app_module._quota_reservations.get(job_id) == user["id"]
    assert _ledger(app_module).get(job_id) == user["id"]
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 9

    # 恢复后重试成功，余额与台账都归位
    state["fail"] = False
    assert app_module._refund_quota(job_id) is True
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 10
    assert _ledger(app_module) == {}


def test_failed_job_refunds_reservation(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch
):
    """失败任务退费：预占归还，total_tasks_used 不增加。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    _set_remaining(db_client, user["id"], 3)

    class _Exploding:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(app_module, "PDF2SkillsPipeline", _Exploding)

    resp = _upload(client, headers, small_pdf, "fail.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]
    assert resp.get_json()["remaining_tasks"] == 2

    status = _wait_terminal(client, job_id, headers)
    assert status["status"] == "failed", status

    row = _user_row(db_client, user["id"])
    assert row["remaining_tasks"] == 3
    assert row["total_tasks_used"] == 0
    app_module.job_store.delete(job_id)


def test_stop_refunds_reservation(client, app_module, dev_login, db_client):
    """停止任务退费，且重复停止不会重复归还。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    job_id = f"quota-stop-{uuid.uuid4()}"

    reserved, _remaining = app_module._reserve_quota(job_id, user)
    assert reserved is True
    assert app_module.job_store.create(
        job_id,
        {"status": "processing", "filename": "stop.pdf", "user_id": user["id"]},
    )

    try:
        resp = client.post(f"/api/stop/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert _user_row(db_client, user["id"])["remaining_tasks"] == 10

        # 已是终态：再停止被拒，余额不会被重复归还
        again = client.post(f"/api/stop/{job_id}", headers=headers)
        assert again.status_code == 400
        assert _user_row(db_client, user["id"])["remaining_tasks"] == 10
    finally:
        app_module.job_store.delete(job_id)


def test_stop_settles_quota_before_waiting_for_worker(
    client, app_module, dev_login, db_client, monkeypatch
):
    """停止：归还必须早于 wait_for_exit。

    `request_stop` 一成功终态就冻结、`/api/status` 立刻可见 stopped；结算若排在
    等线程退出之后，用户在整个等待窗口里看到的都是「已停炉、余额还是 9」。
    这里直接卡在等待入口检查，不依赖 sleep 撞窗口。
    """
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    job_id = f"quota-stop-order-{uuid.uuid4()}"

    assert app_module._reserve_quota(job_id, user)[0] is True
    assert app_module.job_store.create(
        job_id,
        {"status": "processing", "filename": "stop-order.pdf", "user_id": user["id"]},
    )

    observed = {}
    real_wait = app_module.job_store.wait_for_exit

    def spy(target_job_id, timeout):
        observed["remaining"] = _user_row(db_client, user["id"])["remaining_tasks"]
        observed["reserved"] = target_job_id in app_module._quota_reservations
        return real_wait(target_job_id, timeout)

    monkeypatch.setattr(app_module.job_store, "wait_for_exit", spy)

    try:
        resp = client.post(f"/api/stop/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert observed["remaining"] == 10, "stopped 已可见时余额必须已经归还"
        assert observed["reserved"] is False
    finally:
        app_module.job_store.delete(job_id)


def test_delete_refunds_unsettled_job_only(client, app_module, dev_login, db_client):
    """删除未完成任务归还预占；删除已完成任务不归还（已计次）。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    pending_job = f"quota-delete-pending-{uuid.uuid4()}"
    assert app_module._reserve_quota(pending_job, user)[0] is True
    assert app_module.job_store.create(
        pending_job,
        {"status": "processing", "filename": "pending.pdf", "user_id": user["id"]},
    )
    assert _user_row(db_client, user["id"])["remaining_tasks"] == 9

    try:
        resp = client.delete(f"/api/delete/{pending_job}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert _user_row(db_client, user["id"])["remaining_tasks"] == 10
    finally:
        app_module.job_store.delete(pending_job)

    done_job = f"quota-delete-done-{uuid.uuid4()}"
    assert app_module._reserve_quota(done_job, user)[0] is True
    assert app_module._commit_quota(done_job) is True
    assert app_module.job_store.create(
        done_job,
        {"status": "completed", "filename": "done.pdf", "user_id": user["id"], "progress": 100},
    )

    try:
        resp = client.delete(f"/api/delete/{done_job}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        row = _user_row(db_client, user["id"])
        assert row["remaining_tasks"] == 9
        assert row["total_tasks_used"] == 1
    finally:
        app_module.job_store.delete(done_job)


def test_admin_upload_keeps_unlimited_semantics(
    client, app_module, app_env, dev_login, small_pdf, db_client, monkeypatch
):
    """管理员不预占：响应 -1，库里余额不变。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    app_env(ADMIN_PHONES=app_module._normalize_phone(user["phone"]))
    monkeypatch.setattr(app_module, "process_pdf", lambda *args, **kwargs: None)

    resp = _upload(client, headers, small_pdf, "admin.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["remaining_tasks"] == -1

    try:
        row = _user_row(db_client, user["id"])
        assert row["remaining_tasks"] == 10
        assert row["total_tasks_used"] == 0
        assert app_module._quota_reservations.get(body["job_id"]) is None
    finally:
        app_module.job_store.delete(body["job_id"])


# ---------------------------------------------------------------------------
# Supabase 侧：条件更新（CAS）路径
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _FakeTable:
    """最小 PostgREST 替身：只有 WHERE 全部匹配才更新，并按 count 头返回影响行数。"""

    def __init__(self, row, log, force_miss=False, miss_consumes=False):
        self.row = row
        self.log = log
        self.force_miss = force_miss
        self.miss_consumes = miss_consumes
        self._filters = []
        self._pending = None

    def select(self, columns=None):
        return self

    def update(self, values, count=None):
        self.log.append(dict(values))
        self._pending = values
        return self

    def eq(self, column, value):
        self._filters.append((column, value))
        return self

    def execute(self):
        matched = all(self.row.get(column) == value for column, value in self._filters)
        if self._pending is None:
            return _Resp([dict(self.row)] if matched else [])
        if matched and not self.force_miss:
            self.row.update(self._pending)
            return _Resp([dict(self.row)], count=1)
        if self.miss_consumes and self._pending:
            # 模拟并发对手把最后几次余额抢走
            for column in self._pending:
                self.row[column] = 0
        return _Resp([], count=0)


class _FakeSupabaseClient:
    """没有本地原子方法，走 `_cas_field_delta` 的条件更新分支。"""

    def __init__(self, row, force_miss=False, miss_consumes=False):
        self.row = row
        self.force_miss = force_miss
        self.miss_consumes = miss_consumes
        self.updates = []

    def table(self, name):
        return _FakeTable(
            self.row,
            self.updates,
            force_miss=self.force_miss,
            miss_consumes=self.miss_consumes,
        )


def test_cas_path_consumes_and_guards(app_module):
    """Supabase 分支：条件更新按旧值比较，余额不足时不写库。"""
    row = {"id": "u-1", "remaining_tasks": 2, "total_tasks_used": 0}
    client = _FakeSupabaseClient(row)

    assert app_module._consume_quota(client, "u-1") == 1
    assert app_module._consume_quota(client, "u-1") == 0
    assert app_module._consume_quota(client, "u-1") is None
    assert app_module._release_quota(client, "u-1") == 1
    assert app_module._record_task_used(client, "u-1") == 1
    assert row["remaining_tasks"] == 1
    assert row["total_tasks_used"] == 1


def test_cas_contention_raises_instead_of_reporting_exhausted(app_module):
    """重试耗尽但余额未必为 0：抛 QuotaContentionError（上传回 503，不谎报 403）。"""
    row = {"id": "u-2", "remaining_tasks": 5, "total_tasks_used": 0}
    client = _FakeSupabaseClient(row, force_miss=True)

    with pytest.raises(app_module.QuotaContentionError):
        app_module._consume_quota(client, "u-2")
    assert row["remaining_tasks"] == 5


def test_cas_exhausted_after_balance_drains_returns_none(app_module):
    """争抢期间余额被抢空：重试后的补读应判定「配额用完」而不是争抢失败。"""
    row = {"id": "u-3", "remaining_tasks": 1, "total_tasks_used": 0}
    client = _FakeSupabaseClient(row, force_miss=True, miss_consumes=True)

    assert app_module._consume_quota(client, "u-3") is None
    assert row["remaining_tasks"] == 0


def test_atomic_quota_update_rolls_back_on_error():
    """本地原子语句失败后必须回滚，不能把脏事务留给下一个请求。"""
    from storage.database.local_db import LocalSupabaseClient

    calls = []

    class _BrokenSession:
        def execute(self, statement):
            raise RuntimeError("db error")

        def rollback(self):
            calls.append("rollback")

    stub = types.SimpleNamespace(_session=_BrokenSession())

    with pytest.raises(RuntimeError):
        LocalSupabaseClient._atomic_quota_update(stub, None)
    assert calls == ["rollback"]


def test_upload_returns_503_on_quota_contention(client, app_module, dev_login, small_pdf, monkeypatch):
    """预占争抢过密时回 503（可重试），不能回 403 让用户以为额度用完了。"""
    token, _user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    def busy(job_id, user_info):
        raise app_module.QuotaContentionError("busy")

    monkeypatch.setattr(app_module, "_reserve_quota", busy)

    resp = _upload(client, headers, small_pdf)

    assert resp.status_code == 503
    assert "busy" in resp.get_json()["error"].lower()
