"""失败清单重试（`storage_gc.py --retry-failures`）。

清单里的 `target` 已打码，重试必须按 `job_id` + 布局段找回真实 owner 且打码段一致
才删。用临时目录 + 假 backend 覆盖：成功清理后移除、部分失败保留并累加
`retry_count`、坏行跳过不中断、重复运行幂等。
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from storage.port import DeleteReport, mask_key  # noqa: E402  （必须先补 sys.path）


def _load_gc():
    path = REPO_ROOT / "scripts" / "storage_gc.py"
    spec = importlib.util.spec_from_file_location("storage_gc_failures_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def storage_gc():
    return _load_gc()


class _FakeStorage:
    """假 backend：记录每次调用；`fail_prefixes` 里的前缀抛错，不触网。"""

    backend = "local"

    def __init__(self, fail_prefixes=()):
        self.prefix_calls = []
        self.key_calls = []
        self._fail_prefixes = set(fail_prefixes)

    def delete_prefix(self, prefix):
        self.prefix_calls.append(prefix)
        if prefix in self._fail_prefixes:
            # 本地权限/IO 失败的典型形态：错误串里带完整 owner
            raise PermissionError(f"[Errno 13] Permission denied: '/srv/data/storage/{prefix}'")
        return DeleteReport(backend=self.backend, deleted=1)

    def delete(self, keys):
        self.key_calls.extend(keys)
        return DeleteReport(backend=self.backend, deleted=len(keys))


@pytest.fixture
def env(monkeypatch, tmp_path):
    """临时 LOCAL_DATA_DIR + 本地后端；返回 (存储根, 清单路径)。"""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("USE_LOCAL_STORAGE", "true")
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    return root, tmp_path / "storage_gc_failures.jsonl"


def _make_job_dir(root, layout, owner, job_id, filename="output.zip"):
    path = root / layout / owner / job_id
    path.mkdir(parents=True, exist_ok=True)
    (path / filename).write_bytes(b"PK\x03\x04 gc")
    return path


def _entry(target, job_id, op="prefix"):
    """按 app.py `_record_storage_failure` 的字段造一条清单记录。"""
    return {
        "ts": "2026-01-01T00:00:00",
        "backend": "local",
        "op": op,
        "target": mask_key(target),
        "job_id": job_id,
        "error": "RuntimeError: boom",
    }


def _write(path, entries, extra_lines=()):
    lines = [json.dumps(entry, ensure_ascii=False) for entry in entries]
    path.write_text("\n".join(lines + list(extra_lines)) + "\n", encoding="utf-8")


def _read(path):
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_retry_cleans_and_removes_entries(storage_gc, env, monkeypatch, capsys):
    """三种 target 形态都还原真实 owner 并删掉，成功后整份清单消失。"""
    root, failures = env
    o1, o2, o3 = "user_+8613800138000_aa", "user_+8613800138001_bb", "user_+8613800138002_cc"
    j1, j2, j3 = "job-prefix-1", "job-key-2", "job-bulk-3"
    _make_job_dir(root, "skills", o1, j1)
    _make_job_dir(root, "uploads", o2, j2, filename="original.pdf")
    _make_job_dir(root, "uploads", o3, j3)
    _write(failures, [
        _entry(f"skills/{o1}/{j1}", j1),
        _entry(f"uploads/{o2}/{j2}/original.pdf", j2, op="delete"),
        # 批量按键删除失败时 app.py 记的是 `keys=N`，没有 key 名
        _entry("keys=2", j3, op="delete"),
    ])
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)

    code = storage_gc.main(["--retry-failures", "--apply"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_OK
    assert "cleaned=3" in out and "kept=0" in out
    # 删的必须是还原后的真实路径，不能把打码串直接交给 backend
    assert storage.prefix_calls == [f"skills/{o1}/{j1}", f"uploads/{o3}/{j3}"]
    assert storage.key_calls == [f"uploads/{o2}/{j2}/original.pdf"]
    assert "****" not in json.dumps(storage.prefix_calls + storage.key_calls)
    assert not failures.exists(), "全部清理成功时应删掉空清单"


def test_retry_keeps_failed_entries_with_retry_count(storage_gc, env, monkeypatch, capsys):
    """部分失败：失败条目保留并累加 retry_count，成功条目移除。"""
    root, failures = env
    owner, owner2 = "user_+8613800138010_aa", "user_+8613800138011_bb"
    bad_id, good_id = "job-stuck-1", "job-gone-2"
    bad_prefix = f"skills/{owner}/{bad_id}"
    _make_job_dir(root, "skills", owner, bad_id)
    _make_job_dir(root, "skills", owner2, good_id)
    _write(failures, [_entry(bad_prefix, bad_id), _entry(f"skills/{owner2}/{good_id}", good_id)])
    storage = _FakeStorage(fail_prefixes={bad_prefix})
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)

    code = storage_gc.main(["--retry-failures", "--apply"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_FAILURES
    assert "failed=1" in out and "cleaned=1" in out
    assert owner not in out, "日志里的 owner 必须打码"
    kept = _read(failures)
    assert len(kept) == 1 and kept[0]["job_id"] == bad_id
    assert kept[0]["retry_count"] == 1 and kept[0]["last_retry_at"]
    assert "****" in kept[0]["target"], "保留的 target 仍是打码形态"
    assert owner not in failures.read_text(encoding="utf-8")

    # 再跑一轮：仍失败则继续累加，不清零
    assert storage_gc.main(["--retry-failures", "--apply"]) == storage_gc.EXIT_FAILURES
    assert _read(failures)[0]["retry_count"] == 2
def test_retry_skips_bad_lines(storage_gc, env, monkeypatch, capsys):
    """坏行跳过不中断：解析失败/缺 job_id 的行原样保留，好行照常处理。"""
    root, failures = env
    owner, job_id = "user_+8613800138020_aa", "job-good-1"
    _make_job_dir(root, "skills", owner, job_id)
    broken = '{"ts": "2026-01-01", "job_id": '      # 截断的 JSON
    no_job = json.dumps({"ts": "2026-01-01", "target": "skills/x/y", "op": "prefix"})
    _write(failures, [_entry(f"skills/{owner}/{job_id}", job_id)], [broken, no_job])
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)

    code = storage_gc.main(["--retry-failures", "--apply"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_OK
    assert "skipped_bad=2" in out and "cleaned=1" in out
    assert failures.read_text(encoding="utf-8").splitlines() == [broken, no_job], "坏行必须原样保留"


def test_retry_dry_run_then_idempotent_repeat(storage_gc, env, monkeypatch, capsys):
    """默认只打印；目标已消失视为已清理，第二轮不再产生删除动作；根缺失不动清单。"""
    root, failures = env
    owner = "user_+8613800138030_aa"
    live_id, gone_id = "job-live-1", "job-gone-2"
    _make_job_dir(root, "uploads", owner, live_id)
    (root / "skills").mkdir(parents=True, exist_ok=True)   # 两布局都健在，不触发布局拦停
    _write(failures, [
        _entry(f"uploads/{owner}/{live_id}", live_id),
        _entry(f"skills/{owner}/{gone_id}", gone_id),   # 目录早已不在
    ])
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)
    before = failures.read_text(encoding="utf-8")

    assert storage_gc.main(["--retry-failures"]) == storage_gc.EXIT_OK
    out = capsys.readouterr().out
    assert "retry_candidates=2" in out
    assert storage.prefix_calls == [] and failures.read_text(encoding="utf-8") == before

    assert storage_gc.main(["--retry-failures", "--apply"]) == storage_gc.EXIT_OK
    capsys.readouterr()
    assert storage.prefix_calls == [f"uploads/{owner}/{live_id}"]
    assert not failures.exists()

    assert storage_gc.main(["--retry-failures", "--apply"]) == storage_gc.EXIT_OK
    assert "entries=0" in capsys.readouterr().out
    assert storage.prefix_calls == [f"uploads/{owner}/{live_id}"], "第二轮不得重复删除"

    # 存储根缺失时不动清单，避免把「还在」误判成「已清空」
    _write(failures, [_entry(f"uploads/{owner}/{live_id}", live_id)])
    before = failures.read_text(encoding="utf-8")
    root.rename(root.with_name("moved"))
    assert storage_gc.main(["--retry-failures", "--apply"]) == storage_gc.EXIT_OK
    assert "retry_skipped" in capsys.readouterr().out
    assert failures.read_text(encoding="utf-8") == before


def test_retry_keeps_entry_when_dir_unreadable(storage_gc, env, monkeypatch, capsys):
    """目录不可读 ≠ 已清理：计失败、保留条目、打 resolve_unavailable（P1）。"""
    if os.geteuid() == 0:
        # root 无视 000 权限，stat 仍成功，用例会退化成「假红」而不是验证行为
        pytest.skip("root 下 chmod 000 不生效，跳过权限用例")
    root, failures = env
    owner, job_id = "user_+8613800138060_aa", "job-noperm-1"
    job_dir = _make_job_dir(root, "skills", owner, job_id)
    _write(failures, [_entry(f"skills/{owner}/{job_id}", job_id)])
    owner_dir = job_dir.parent
    owner_dir.chmod(0o000)
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)
    try:
        code = storage_gc.main(["--retry-failures", "--apply"])
        out = capsys.readouterr().out
    finally:
        owner_dir.chmod(0o755)

    assert code == storage_gc.EXIT_FAILURES
    assert "resolve_unavailable" in out
    assert storage.prefix_calls == [] and storage.key_calls == []
    kept = _read(failures)
    assert len(kept) == 1 and kept[0]["job_id"] == job_id
    assert kept[0]["retry_count"] == 1
    assert job_dir.exists(), "读不到目录时不得删对象，也不得移除条目"


def test_retry_aborts_when_layout_dir_missing(storage_gc, env, monkeypatch, capsys):
    """布局目录整体不存在时整轮拦停：退出 4、backend 零调用、清单逐字节不变。"""
    root, failures = env
    owner, job_id = "user_+8613800138080_aa", "job-layout-1"
    _make_job_dir(root, "uploads", owner, "job-other-1")   # 只有 uploads 布局
    _write(failures, [_entry(f"skills/{owner}/{job_id}", job_id)])
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)
    before = failures.read_bytes()

    # dry-run 不跑还原分支，看不到这条告警
    assert storage_gc.main(["--retry-failures"]) == storage_gc.EXIT_OK
    assert "layout_missing" not in capsys.readouterr().out

    code = storage_gc.main(["--retry-failures", "--apply"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_LAYOUT_MISSING
    assert "layout_missing layout=skills" in out
    assert storage.prefix_calls == [] and storage.key_calls == []
    assert failures.read_bytes() == before, "拦停时清单必须逐字节不变"


def test_retry_aborts_round_when_one_layout_missing(storage_gc, env, monkeypatch, capsys):
    """一布局健康一布局缺失：整轮拦停，健康布局的条目也不删（含 keys=N 兜底）。"""
    root, failures = env
    owner, live_id = "user_+8613800138085_aa", "job-live-1"
    _make_job_dir(root, "uploads", owner, live_id)   # uploads 健康
    _write(failures, [
        _entry(f"uploads/{owner}/{live_id}", live_id),
        # keys=N 兜底没有布局段，视为同时引用 skills + uploads
        _entry("keys=2", "job-bulk-1", op="delete"),
    ])
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)
    before = failures.read_bytes()

    code = storage_gc.main(["--retry-failures", "--apply"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_LAYOUT_MISSING
    assert "layout_missing layout=skills" in out
    assert storage.prefix_calls == [] and storage.key_calls == []
    assert failures.read_bytes() == before
    assert (root / "uploads" / owner / live_id).is_dir(), "健康布局的目录也不能删"


def test_retry_allow_missing_layout_restores_legacy_semantics(
    storage_gc, env, monkeypatch, capsys
):
    """显式 --allow-missing-layout 才回到旧语义：告警后继续删、照常摘除条目。"""
    root, failures = env
    owner, job_id = "user_+8613800138086_aa", "job-layout-2"
    _make_job_dir(root, "uploads", owner, "job-other-1")
    _write(failures, [_entry(f"skills/{owner}/{job_id}", job_id)])
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)

    code = storage_gc.main(["--retry-failures", "--apply", "--allow-missing-layout"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_OK
    assert "layout_missing layout=skills" in out
    assert "cleaned=1" in out
    assert storage.prefix_calls == [] and storage.key_calls == []
    assert not failures.exists()


def test_retry_no_warning_when_layout_exists(storage_gc, env, monkeypatch, capsys):
    """反向断言：布局目录健在时不得打 layout_missing（防「健康布局也报」的变异）。"""
    root, failures = env
    owner, job_id = "user_+8613800138090_aa", "job-healthy-1"
    _make_job_dir(root, "skills", owner, job_id)
    _write(failures, [_entry(f"skills/{owner}/{job_id}", job_id)])
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)

    code = storage_gc.main(["--retry-failures", "--apply"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_OK and "cleaned=1" in out
    assert storage.prefix_calls == [f"skills/{owner}/{job_id}"]
    assert "layout_missing" not in out


def test_retry_no_warning_when_layout_unstatable(storage_gc, env, monkeypatch, capsys):
    """反向断言：布局目录 stat 失败属「无法判断」，只报 resolve_unavailable。

    自指软链让 `stat` 抛 ELOOP（`unknown`），用来钉住「只有 absent 才告警」：
    条件写成 `!= "dir"` 时这里会误报 layout_missing。
    """
    root, failures = env
    owner, job_id = "user_+8613800138091_aa", "job-eloop-1"
    (root / "skills").symlink_to("skills")
    _write(failures, [_entry(f"skills/{owner}/{job_id}", job_id)])
    storage = _FakeStorage()
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)

    code = storage_gc.main(["--retry-failures", "--apply"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_FAILURES
    assert code != storage_gc.EXIT_LAYOUT_MISSING, "unknown 不得按 absent 拦停整轮"
    assert "resolve_unavailable" in out
    assert "layout_missing" not in out
    assert storage.prefix_calls == [] and storage.key_calls == []
    assert _read(failures)[0]["job_id"] == job_id


def test_retry_count_non_numeric_is_tolerated(storage_gc, env, monkeypatch, capsys):
    """清单里 retry_count 被写坏成非数字时按 0 处理，不 traceback 退出。"""
    root, failures = env
    owner, job_id = "user_+8613800138070_aa", "job-badcount-1"
    bad_prefix = f"skills/{owner}/{job_id}"
    _make_job_dir(root, "skills", owner, job_id)
    entry = _entry(bad_prefix, job_id)
    entry["retry_count"] = "oops"
    _write(failures, [entry])
    storage = _FakeStorage(fail_prefixes={bad_prefix})
    monkeypatch.setattr(storage_gc, "get_storage", lambda: storage)

    code = storage_gc.main(["--retry-failures", "--apply"])
    out = capsys.readouterr().out

    assert code == storage_gc.EXIT_FAILURES
    assert "retry_count_invalid" in out and "retry_count=1" in out
    assert _read(failures)[0]["retry_count"] == 1
