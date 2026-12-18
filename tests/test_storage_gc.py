"""孤儿清理脚本（阶段 4 切片 3，见 docs/storage-consistency.md §5.4）。

覆盖三类关键行为：
- 默认 dry-run 只打印候选，目录一个都不动；
- `--apply` 才删，且只删「不在 user_skills、超龄」的孤儿，活跃目录保留；
- 删除失败写 `storage_gc_failures.jsonl`（追加一行一个 JSON）并以非 0 退出；
- DB 不可用时 fail closed（打印 `db_unavailable abort`，不删任何东西）。
"""

import importlib.util
import json
import os
import shutil
import time
import types
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_gc():
    path = REPO_ROOT / "scripts" / "storage_gc.py"
    spec = importlib.util.spec_from_file_location("storage_gc_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def storage_gc():
    return _load_gc()


def _owner(prefix="gc"):
    return f"{prefix}{uuid.uuid4().hex[:8]}"


def _storage_root():
    return Path(os.environ["LOCAL_DATA_DIR"]) / "storage"


def _make_job_dir(layout, owner, job_id, age_hours=48.0, filename="output.zip"):
    """造一个符合布局的任务目录，并把目录 mtime 调到 age_hours 小时前。"""
    path = _storage_root() / layout / owner / job_id
    path.mkdir(parents=True, exist_ok=True)
    (path / filename).write_bytes(b"PK\x03\x04 gc")
    stamp = time.time() - age_hours * 3600
    os.utime(path, (stamp, stamp))
    return path


def _insert_active_row(db_client, owner, job_id):
    db_client.table("user_skills").insert({
        "user_id": owner,
        "job_id": job_id,
        "pdf_name": "book.pdf",
        "skills_count": 1,
        "skills_data": {"skills": []},
        "status": "completed",
    }).execute()


def _cleanup(paths, db_client=None, job_ids=(), owners=()):
    for path in paths:
        shutil.rmtree(path, ignore_errors=True)
    for owner in owners:
        for layout in ("skills", "uploads"):
            shutil.rmtree(_storage_root() / layout / owner, ignore_errors=True)
    if db_client is not None:
        for job_id in job_ids:
            db_client.table("user_skills").delete().eq("job_id", job_id).execute()


def test_gc_dry_run_keeps_orphans(storage_gc, db_client, capsys):
    """dry-run 只打印候选：孤儿、活跃、未超龄三种目录都不动。"""
    owner = _owner()
    orphan_id = f"gc-orphan-{uuid.uuid4()}"
    active_id = f"gc-active-{uuid.uuid4()}"
    young_id = f"gc-young-{uuid.uuid4()}"

    orphan = _make_job_dir("skills", owner, orphan_id, age_hours=48)
    active = _make_job_dir("skills", owner, active_id, age_hours=48)
    young = _make_job_dir("uploads", owner, young_id, age_hours=0)
    _insert_active_row(db_client, owner, active_id)

    try:
        code = storage_gc.main(["--dry-run"])
        out = capsys.readouterr().out

        assert code == storage_gc.EXIT_OK
        assert orphan_id in out
        assert active_id not in out, "user_skills 里的活跃任务不应成为候选"
        assert young_id not in out, "未超过最小年龄的目录不应成为候选"
        assert "candidates=1" in out

        # dry-run 一个目录都不能动
        assert orphan.exists() and active.exists() and young.exists()
    finally:
        _cleanup([orphan, active, young], db_client, [active_id], [owner])


def test_gc_apply_deletes_only_orphans(storage_gc, db_client, capsys):
    """--apply 才删：孤儿被删，活跃（DB 有行）与未超龄目录保留。"""
    owner = _owner()
    orphan_id = f"gc-apply-orphan-{uuid.uuid4()}"
    active_id = f"gc-apply-active-{uuid.uuid4()}"
    young_id = f"gc-apply-young-{uuid.uuid4()}"

    orphan = _make_job_dir("skills", owner, orphan_id, age_hours=48)
    active = _make_job_dir("skills", owner, active_id, age_hours=48)
    young = _make_job_dir("uploads", owner, young_id, age_hours=0)
    _insert_active_row(db_client, owner, active_id)

    try:
        code = storage_gc.main(["--apply"])
        out = capsys.readouterr().out

        assert code == storage_gc.EXIT_OK
        assert "deleted=1" in out
        assert not orphan.exists(), "孤儿目录应被删除"
        assert active.exists(), "活跃目录不得被删"
        assert young.exists(), "未超龄目录不得被删"
    finally:
        _cleanup([orphan, active, young], db_client, [active_id], [owner])


def test_gc_limit_caps_candidates(storage_gc, db_client, capsys):
    """--limit 限制单次处理的候选数，其余留到下次。"""
    owner = _owner()
    ids = [f"gc-limit-{uuid.uuid4()}" for _ in range(2)]
    dirs = [_make_job_dir("skills", owner, job_id, age_hours=48) for job_id in ids]

    try:
        code = storage_gc.main(["--dry-run", "--limit", "1"])
        out = capsys.readouterr().out
        assert code == storage_gc.EXIT_OK
        assert "candidates=1" in out
        assert all(path.exists() for path in dirs)
    finally:
        _cleanup(dirs, None, (), [owner])


def test_gc_fail_closed_when_db_rows_truncated(storage_gc, monkeypatch, capsys):
    """DB 返回拉满 1000 行视为可能被截断：放弃本轮，绝不删除（B1 护栏）。"""
    owner = _owner()
    job_id = f"gc-truncated-{uuid.uuid4()}"
    orphan = _make_job_dir("skills", owner, job_id, age_hours=48)

    class _RowCountClient:
        def __init__(self, count):
            self._count = count

        def table(self, name):
            return self

        def select(self, *args, **kwargs):
            return self

        def execute(self):
            return types.SimpleNamespace(
                data=[{"job_id": f"live-{index}"} for index in range(self._count)]
            )

    import storage.database.supabase_client as supabase_module

    try:
        # 边界下（999 行）仍正常统计候选
        monkeypatch.setattr(
            supabase_module,
            "get_supabase_client",
            lambda *args, **kwargs: _RowCountClient(storage_gc.DB_ROW_LIMIT - 1),
        )
        assert storage_gc.main(["--dry-run"]) == storage_gc.EXIT_OK
        assert "candidates=1" in capsys.readouterr().out

        # 拉满 1000 行：fail closed，一个目录都不动
        monkeypatch.setattr(
            supabase_module,
            "get_supabase_client",
            lambda *args, **kwargs: _RowCountClient(storage_gc.DB_ROW_LIMIT),
        )
        code = storage_gc.main(["--apply"])
        out = capsys.readouterr().out
        assert code == storage_gc.EXIT_DB_UNAVAILABLE
        assert "db_unavailable abort" in out
        assert orphan.exists(), "行数拉满时不得删除任何目录"
    finally:
        _cleanup([orphan], None, (), [owner])


def test_gc_rejects_negative_limit(storage_gc):
    """`--limit` 为负数时报错退出，不能静默变成“不限”。"""
    owner = _owner()
    job_id = f"gc-neglimit-{uuid.uuid4()}"
    orphan = _make_job_dir("skills", owner, job_id, age_hours=48)

    try:
        with pytest.raises(SystemExit) as excinfo:
            storage_gc.main(["--apply", "--limit", "-1"])
        assert excinfo.value.code != 0
        assert orphan.exists(), "参数非法时不得删除"
    finally:
        _cleanup([orphan], None, (), [owner])


def test_gc_apply_limit_processes_one_candidate(storage_gc, capsys):
    """`--apply --limit 1` 只处理一个候选，其余保留到下次。"""
    owner = _owner()
    ids = [f"gc-apply-limit-{uuid.uuid4()}" for _ in range(2)]
    dirs = [_make_job_dir("skills", owner, job_id, age_hours=48) for job_id in ids]

    try:
        code = storage_gc.main(["--apply", "--limit", "1"])
        out = capsys.readouterr().out

        assert code == storage_gc.EXIT_OK
        assert "candidates=1" in out
        assert "deleted=1" in out
        assert sum(1 for path in dirs if path.exists()) == 1
    finally:
        _cleanup(dirs, None, (), [owner])


def test_gc_failure_is_recorded(storage_gc, monkeypatch, capsys):
    """删除抛错：失败清单追加 job_id 与错误摘要，目录保留且退出码非 0。"""
    owner = _owner()
    job_id = f"gc-fail-{uuid.uuid4()}"
    orphan = _make_job_dir("skills", owner, job_id, age_hours=48)

    failures_file = Path(os.environ["LOCAL_DATA_DIR"]) / "storage_gc_failures.jsonl"
    before = failures_file.read_text(encoding="utf-8").splitlines() if failures_file.exists() else []

    class _BoomStorage:
        backend = "local"

        def delete_prefix(self, prefix):
            # 本地权限/IO 失败的典型形态：绝对路径里带完整 owner
            raise PermissionError(
                f"[Errno 13] Permission denied: '/srv/data/storage/{prefix}/output.zip'"
            )

    monkeypatch.setattr(storage_gc, "get_storage", lambda: _BoomStorage())
    try:
        code = storage_gc.main(["--apply"])
        out = capsys.readouterr().out

        assert code == storage_gc.EXIT_FAILURES
        assert "failed=1" in out
        assert orphan.exists(), "删除失败时目录必须保留"

        lines = failures_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) - len(before) == 1
        entry = json.loads(lines[-1])
        assert entry["job_id"] == job_id
        assert "Permission denied" in entry["error"], "错误形态应保留，不能被整段吞掉"
        assert owner not in failures_file.read_text(encoding="utf-8"), "失败清单里的 user 段必须打码"
        assert "****" in entry["error"]
    finally:
        _cleanup([orphan], None, (), [owner])


def test_gc_fail_closed_when_db_unavailable(storage_gc, monkeypatch, capsys):
    """DB 查询失败直接退出，哪怕带了 --apply 也不删任何目录。"""
    owner = _owner()
    job_id = f"gc-dbdown-{uuid.uuid4()}"
    orphan = _make_job_dir("skills", owner, job_id, age_hours=48)

    def _raise():
        raise RuntimeError("db down")

    monkeypatch.setattr(storage_gc, "_db_job_ids", _raise)
    try:
        code = storage_gc.main(["--apply"])
        out = capsys.readouterr().out

        assert code == storage_gc.EXIT_DB_UNAVAILABLE
        assert "db_unavailable abort" in out
        assert orphan.exists(), "fail closed：DB 不可用时不得删除"
    finally:
        _cleanup([orphan], None, (), [owner])
