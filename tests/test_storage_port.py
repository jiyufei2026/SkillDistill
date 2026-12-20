"""StoragePort 契约、前缀删除与删除失败清单（阶段 4 切片 3）。

覆盖 docs/storage-consistency.md §2（端口与 key 规则）与 §5.2/§5.3
（前缀删除、失败清单、删除顺序）：

- 本地端口 put/get/exists/url/delete_prefix 的完整闭环；
- key 与前缀的校验边界（绝对路径、`..`、反斜杠、段数不足）；
- 删除任务时 `index.md` 这类 DB 未引用的对象也随前缀清掉（S2）；
- DB 查询失败时仍按快照清理原件（S14）；
- 删除失败写 `storage_gc_failures.jsonl` 且保留 DB 行（避免「DB 删了、对象还在」）；
- S3 后端用注入的假客户端验证 list/批删与失败聚合，不触网（§1.4）。
"""

import json
import logging
import os
import shutil
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
# 与 conftest 的导入期顺序一致：src 供 storage.* 导入，tests/stubs 供离线替身
sys.path.insert(0, str(REPO_ROOT / "tests" / "stubs"))
sys.path.insert(0, str(REPO_ROOT / "src"))

from storage.port import (  # noqa: E402
    DeleteReport,
    InvalidStorageKey,
    get_storage,
    job_prefixes,
    validate_key,
    validate_prefix,
)
from storage.s3_storage import (  # noqa: E402
    LocalBackend,
    S3Backend,
    upload_job_outputs,
)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _storage_root():
    return Path(os.environ["LOCAL_DATA_DIR"]) / "storage"


def _owner(prefix="portu"):
    return f"{prefix}{uuid.uuid4().hex[:8]}"


def _job_id(prefix="port"):
    return f"{prefix}-{uuid.uuid4()}"


def _write_object(key, content=b"PK\x03\x04 port object"):
    path = _storage_root() / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _create_job(app_module, job_id, user_id, **extra):
    data = {
        "status": "completed",
        "filename": "book.pdf",
        "progress": 100,
        "current_step": "完成",
        "user_id": user_id,
    }
    data.update(extra)
    assert app_module.job_store.create(job_id, data), f"任务创建失败: {job_id}"


def _cleanup_job(app_module, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(app_module.OUTPUT_FOLDER / job_id, ignore_errors=True)


def _count_files(root):
    if not root.is_dir():
        return 0
    return sum(1 for item in root.rglob("*") if item.is_file())


def test_local_port_roundtrip(app_module):
    """本地端口闭环：put → exists → get → url → delete_prefix 后对象与目录都消失。"""
    port = get_storage()
    assert port.backend == "local"
    assert isinstance(port, LocalBackend)

    owner = _owner()
    job_id = _job_id("roundtrip")
    key = f"skills/{owner}/{job_id}/output.zip"
    port.put(key, b"PK\x03\x04roundtrip")
    try:
        assert port.exists(key) is True
        assert port.get(key) == b"PK\x03\x04roundtrip"

        with app_module.app.test_request_context():
            assert port.url(key).endswith(f"/api/local-download/{key}")

        report = port.delete_prefix(f"skills/{owner}/{job_id}")
        assert report.backend == "local"
        assert report.deleted == 1
        assert report.failed == []

        assert port.exists(key) is False
        assert not (_storage_root() / f"skills/{owner}/{job_id}").exists(), "空目录应被清掉"
    finally:
        shutil.rmtree(_storage_root() / "skills" / owner, ignore_errors=True)


def test_port_rejects_invalid_keys_and_prefixes(app_module):
    """非法 key/前缀一律抛 `InvalidStorageKey`，且不触碰存储根目录。"""
    root = _storage_root()
    root.mkdir(parents=True, exist_ok=True)
    before = _count_files(root)
    port = get_storage()

    bad_keys = [
        "/skills/u/j/f",
        "skills/u/../v/f",
        "skills\\u\\j\\f",
        "skills/u",
        "",
        "other/u/j/f",
        "skills/u/j/..",
    ]
    for bad_key in bad_keys:
        with pytest.raises(InvalidStorageKey):
            validate_key(bad_key)
        with pytest.raises(InvalidStorageKey):
            port.put(bad_key, b"x")
        # 批量删除不中断：非法 key 进失败清单，不会被当成已删
        report = port.delete([bad_key])
        assert report.deleted == 0
        assert [target for target, _err in report.failed] == [bad_key]

    bad_prefixes = ["", "skills", "skills/u", "skills/u/../v", "uploads", "/skills/u/j"]
    for bad_prefix in bad_prefixes:
        with pytest.raises(InvalidStorageKey):
            validate_prefix(bad_prefix)
        with pytest.raises(InvalidStorageKey):
            port.delete_prefix(bad_prefix)

    # 校验失败必须在落盘之前：根目录下文件数不变
    assert _count_files(root) == before


def test_job_prefixes_rejects_unsafe_segments():
    """user_id/job_id 含 `/`、`..` 时不能拼前缀（S15 的安全边界）。"""
    with pytest.raises(InvalidStorageKey):
        job_prefixes("user/../other", _job_id())
    with pytest.raises(InvalidStorageKey):
        job_prefixes(_owner(), "../escape")
    skills_prefix, uploads_prefix = job_prefixes("safe-user", "safe-job")
    assert skills_prefix == "skills/safe-user/safe-job"
    assert uploads_prefix == "uploads/safe-user/safe-job"


def test_upload_outputs_includes_index_for_prefix_cleanup(app_module):
    """`index.md` 与其它产物同布局上传，删除时被前缀一并清掉（不单独入库）。"""
    owner = _owner()
    job_id = _job_id("index")
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True)
    try:
        (output_dir / "skills_output.zip").write_bytes(b"PK\x03\x04index")
        (output_dir / "metadata.json").write_text("{}", encoding="utf-8")
        (output_dir / "index.md").write_text("# index", encoding="utf-8")

        keys = upload_job_outputs(owner, job_id, output_dir)
        assert set(keys) == {"zip_key", "metadata_key", "index_key"}

        port = get_storage()
        for key in keys.values():
            assert port.exists(key) is True
        assert port.exists(f"skills/{owner}/{job_id}/index.md") is True

        report = port.delete_prefix(f"skills/{owner}/{job_id}")
        assert report.deleted == 3
        assert not (_storage_root() / f"skills/{owner}/{job_id}").exists()
    finally:
        shutil.rmtree(output_dir, ignore_errors=True)
        shutil.rmtree(_storage_root() / "skills" / owner, ignore_errors=True)


def test_upload_outputs_rejects_unsafe_user_segment(app_module):
    """user_id 含路径分隔符时拒绝上传，不生成越界 key（S15）。"""
    output_dir = app_module.OUTPUT_FOLDER / f"unsafe-{uuid.uuid4()}"
    output_dir.mkdir(parents=True)
    try:
        (output_dir / "skills_output.zip").write_bytes(b"PK")
        with pytest.raises(InvalidStorageKey):
            upload_job_outputs("user/../victim", _job_id("unsafe"), output_dir)
    finally:
        shutil.rmtree(output_dir, ignore_errors=True)


def test_delete_job_removes_unknown_prefix_object(client, app_module, dev_login):
    """删除任务时 `index.md`（DB 未引用）与父目录都必须消失（S2/S13）。"""
    token, user = dev_login()
    job_id = _job_id("unknown-prefix")
    index_key = f"skills/{user['id']}/{job_id}/index.md"
    index_path = _write_object(index_key, b"# index")
    _create_job(app_module, job_id, user["id"])
    try:
        resp = client.delete(f"/api/delete/{job_id}", headers=_auth(token))
        assert resp.status_code == 200, resp.get_data(as_text=True)

        assert not index_path.exists(), "前缀内的未知对象未被清理"
        assert not index_path.parent.exists(), "空目录未被清理"
        assert app_module.job_store.contains(job_id) is False
    finally:
        _cleanup_job(app_module, job_id)
        shutil.rmtree(index_path.parent, ignore_errors=True)


def test_delete_job_cleans_snapshot_when_db_fails(
    client, app_module, dev_login, monkeypatch
):
    """DB 查询抛错时仍按快照 owner 清原件，且不残留 store 记录（S14）。"""
    token, user = dev_login()
    job_id = _job_id("dbdown")
    original_key = f"uploads/{user['id']}/{job_id}/book.pdf"
    original_path = _write_object(original_key, b"%PDF-1.4")
    _create_job(app_module, job_id, user["id"], original_s3_key=original_key)

    class _BrokenClient:
        def table(self, name):
            raise RuntimeError("db down")

    monkeypatch.setattr(
        app_module, "get_supabase_client", lambda *args, **kwargs: _BrokenClient()
    )
    try:
        resp = client.delete(f"/api/delete/{job_id}", headers=_auth(token))
        assert resp.status_code == 200, resp.get_data(as_text=True)

        assert not original_path.exists(), "DB 不可用时原件仍必须被清理"
        assert not original_path.parent.exists()
        assert app_module.job_store.contains(job_id) is False
    finally:
        _cleanup_job(app_module, job_id)
        shutil.rmtree(original_path.parent, ignore_errors=True)


def test_delete_failure_is_recorded(
    client, app_module, dev_login, db_client, monkeypatch
):
    """前缀删除抛错：接口仍 200、失败清单落盘、DB 行保留待重试。"""
    token, user = dev_login()
    job_id = _job_id("failrec")
    zip_key = f"skills/{user['id']}/{job_id}/output.zip"
    zip_path = _write_object(zip_key)
    _create_job(app_module, job_id, user["id"])
    db_client.table("user_skills").insert({
        "user_id": user["id"],
        "job_id": job_id,
        "pdf_name": "book.pdf",
        "skills_count": 1,
        "skills_data": {"skills": []},
        "status": "completed",
        "zip_storage_key": zip_key,
    }).execute()

    failures_file = Path(os.environ["LOCAL_DATA_DIR"]) / "storage_gc_failures.jsonl"
    before_lines = failures_file.read_text(encoding="utf-8").splitlines() if failures_file.exists() else []

    def boom(self, prefix):
        # 故意把完整 key 塞进错误信息：S3 报错常见形态，落盘前必须脱敏
        raise RuntimeError(f"AccessDenied: {prefix}/output.zip")

    monkeypatch.setattr(LocalBackend, "delete_prefix", boom)
    try:
        resp = client.delete(f"/api/delete/{job_id}", headers=_auth(token))
        assert resp.status_code == 200, resp.get_data(as_text=True)

        assert app_module.job_store.contains(job_id) is False

        # 失败清单：skills / uploads 两个前缀各追加一行，含 job_id 与错误摘要，
        # 且 target 已打码 user 段
        lines = failures_file.read_text(encoding="utf-8").splitlines()
        new_entries = [json.loads(line) for line in lines[len(before_lines):]]
        assert len(new_entries) == 2, new_entries
        assert {entry["op"] for entry in new_entries} == {"prefix"}
        for entry in new_entries:
            assert entry["job_id"] == job_id
            assert "AccessDenied" in entry["error"]
            assert user["id"] not in entry["target"]
            # 错误信息里可能带完整 key（含 user_id），同样必须脱敏
            assert user["id"] not in entry["error"]
        assert {entry["target"].split("/")[0] for entry in new_entries} == {"skills", "uploads"}

        # 对象删除有失败 → DB 行保留，便于人工排查
        rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        assert len(rows) == 1
    finally:
        _cleanup_job(app_module, job_id)
        db_client.table("user_skills").delete().eq("job_id", job_id).execute()
        shutil.rmtree(zip_path.parent, ignore_errors=True)


def test_delete_object_failure_leaves_row_not_downloadable(
    client, app_module, dev_login, db_client, caplog, monkeypatch
):
    """对象删除失败：保留的 DB 行必须落到不可下载终态，/download 不再 200。

    评审复现：删除后内存记录已删、对象仍在、DB 行仍是 completed，
    `/download` 照样 200 并签发地址。修法是把保留行改成 stopped（现有终态），
    同时保留存储 key，剩余对象仍可据此重试清理。

    `delete` 与 `delete_prefix` 两条删除路径都打桩，基线下对象真的还在，
    复现口径与评审一致（只打前缀时按键删除仍会把对象清掉）。
    """
    token, user = dev_login()
    job_id = _job_id("termstate")
    zip_key = f"skills/{user['id']}/{job_id}/output.zip"
    metadata_key = f"skills/{user['id']}/{job_id}/metadata.json"
    zip_path = _write_object(zip_key)
    _write_object(metadata_key, b'{"skills": [{"name": "demo"}]}')
    _create_job(app_module, job_id, user["id"])
    db_client.table("user_skills").insert({
        "user_id": user["id"],
        "job_id": job_id,
        "pdf_name": "book.pdf",
        "skills_count": 1,
        "skills_data": {"skills": []},
        "status": "completed",
        "zip_storage_key": zip_key,
        "metadata_storage_key": metadata_key,
    }).execute()

    def boom_delete(self, keys):
        raise RuntimeError(f"AccessDenied: {sorted(keys)[0]}")

    def boom_prefix(self, prefix):
        raise RuntimeError(f"AccessDenied: {prefix}/output.zip")

    monkeypatch.setattr(LocalBackend, "delete", boom_delete)
    monkeypatch.setattr(LocalBackend, "delete_prefix", boom_prefix)
    try:
        resp = client.delete(f"/api/delete/{job_id}", headers=_auth(token))
        assert resp.status_code == 200, resp.get_data(as_text=True)

        rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        assert len(rows) == 1
        assert rows[0]["status"] == "stopped", "对象没删净时行不能停在可下载的 completed"
        # 行保留的意义是继续追剩余对象：key 不能随之清空
        assert rows[0]["zip_storage_key"] == zip_key
        assert rows[0]["metadata_storage_key"] == metadata_key
        # enrich 不得借 metadata key 把清空过的 skills_data 回填进数据库
        assert not rows[0]["skills_data"]

        # 评审复现点：基线下这里是 200 + download_url；修复后必须 410 且不碰存储
        with caplog.at_level(logging.INFO, logger="app"):
            download = client.get(f"/download/{job_id}", headers=_auth(token))
        assert download.status_code == 410, download.get_data(as_text=True)
        assert "download_url" not in (download.get_json() or {})
        assert "hit=" not in caplog.text, "410 之前不允许访问存储签发地址"

        # 列表侧：stopped 行正常出现，但不回填内容、不回传三个 storage key
        listing = client.get("/api/user/skills", headers=_auth(token)).get_json()
        listed = [row for row in listing["skills"] if row["job_id"] == job_id]
        assert len(listed) == 1
        assert listed[0]["status"] == "stopped"
        assert not listed[0].get("skills_data")
        for key in ("zip_storage_key", "metadata_storage_key", "original_file_storage_key"):
            assert key not in listed[0]

        # 行已终态但对象没删净：明确告知，不谎报「全部清理完成」
        body = resp.get_json()
        assert body["objects_remaining"] >= 1
        assert "storage objects could not be removed" in body["message"]
    finally:
        _cleanup_job(app_module, job_id)
        db_client.table("user_skills").delete().eq("job_id", job_id).execute()
        shutil.rmtree(zip_path.parent, ignore_errors=True)


def test_delete_row_update_failure_returns_5xx(
    client, app_module, dev_login, db_client, monkeypatch
):
    """行改成终态失败时不能回 200「删除成功」：5xx + 明确告知对象未清理（P2-2）。

    这是「行没落到不可下载终态」的兜底口径：`/download` 此时仍会按 completed
    放行，接口必须如实报错，而不是让「删除成功」与「还能下载」同时成立。
    """
    token, user = dev_login()
    job_id = _job_id("rowfail")
    zip_key = f"skills/{user['id']}/{job_id}/output.zip"
    zip_path = _write_object(zip_key)
    _create_job(app_module, job_id, user["id"])
    db_client.table("user_skills").insert({
        "user_id": user["id"],
        "job_id": job_id,
        "pdf_name": "book.pdf",
        "skills_count": 1,
        "skills_data": {"skills": []},
        "status": "completed",
        "zip_storage_key": zip_key,
    }).execute()

    def boom_prefix(self, prefix):
        raise RuntimeError(f"AccessDenied: {prefix}/output.zip")

    monkeypatch.setattr(LocalBackend, "delete_prefix", boom_prefix)

    real_client = app_module.get_supabase_client(use_service_role=True)

    class _UpdateBoomTable:
        """只让 update 抛错；select/delete 仍走真实本地库。"""

        def __init__(self, inner):
            self._inner = inner

        def update(self, data):
            raise RuntimeError("update failed")

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _UpdateBoomClient:
        def table(self, name):
            return _UpdateBoomTable(real_client.table(name))

    monkeypatch.setattr(
        app_module, "get_supabase_client", lambda *args, **kwargs: _UpdateBoomClient()
    )
    try:
        resp = client.delete(f"/api/delete/{job_id}", headers=_auth(token))

        assert resp.status_code == 500, resp.get_data(as_text=True)
        body = resp.get_json()
        assert "Deletion incomplete" in body["error"]
        assert body["objects_remaining"] >= 1
        # 内存记录仍要清掉：删除后任务不能在轮询里复活
        assert app_module.job_store.contains(job_id) is False
        # 行留在 completed 是这次失败的后果，所以接口必须报错而不是报成功
        rows = db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data
        assert len(rows) == 1
        assert rows[0]["status"] == "completed"
    finally:
        _cleanup_job(app_module, job_id)
        db_client.table("user_skills").delete().eq("job_id", job_id).execute()
        shutil.rmtree(zip_path.parent, ignore_errors=True)



def _abs_path_error(owner, prefix):
    """本地权限/IO 失败的典型形态：OSError 自带绝对路径，user 段不在 [1]。"""
    return PermissionError(
        f"[Errno 13] Permission denied: '/var/lib/skilldistill/storage/{prefix}/output.zip'"
    )


def _s3_uri_error(owner, prefix):
    """S3 SDK 常见形态：错误串以 s3://bucket/ 开头，user 段同样不在 [1]。"""
    return RuntimeError(f"Delete failed for s3://bucket/{prefix}")


@pytest.mark.parametrize("mode", ["raised", "reported"], ids=["raised", "reported"])
@pytest.mark.parametrize(
    "make_error", [_abs_path_error, _s3_uri_error], ids=["abs-path", "s3-uri"]
)
def test_delete_failure_redacts_owner_in_any_error_shape(
    client, app_module, dev_login, monkeypatch, caplog, mode, make_error
):
    """错误串不是以 skills|uploads 开头时也必须脱敏：JSONL 与日志都不含完整 user_id。

    覆盖本地后端 `f"{type(e).__name__}: {e}"` 带绝对路径这条最常见路径，
    以及 `s3://bucket/...` 形态；三种泄漏点（清单入库、两处日志）都要挡住。
    """
    token, user = dev_login()
    job_id = _job_id("redact")
    _create_job(app_module, job_id, user["id"])

    failures_file = Path(os.environ["LOCAL_DATA_DIR"]) / "storage_gc_failures.jsonl"
    before_lines = (
        failures_file.read_text(encoding="utf-8").splitlines() if failures_file.exists() else []
    )

    if mode == "raised":
        def boom(self, prefix):
            raise make_error(user["id"], prefix)

        monkeypatch.setattr(LocalBackend, "delete_prefix", boom)
    else:
        class _ReportingStorage:
            backend = "local"

            def delete(self, keys):
                return DeleteReport(backend="local")

            def delete_prefix(self, prefix):
                return DeleteReport(
                    backend="local",
                    failed=[(prefix, str(make_error(user["id"], prefix)))],
                )

        monkeypatch.setattr(app_module, "get_storage", lambda: _ReportingStorage())

    try:
        with caplog.at_level(logging.INFO, logger="app"):
            resp = client.delete(f"/api/delete/{job_id}", headers=_auth(token))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.contains(job_id) is False

        new_lines = failures_file.read_text(encoding="utf-8").splitlines()[len(before_lines):]
        assert new_lines, "失败必须落盘"
        entries = [json.loads(line) for line in new_lines]
        for entry in entries:
            assert user["id"] not in entry["target"]
            assert user["id"] not in entry["error"]
            assert "****" in entry["error"], entry["error"]
        assert all(user["id"] not in line for line in new_lines)

        # 日志同样不得回显完整 user_id（三种泄漏点里的两处日志）
        assert user["id"] not in caplog.text
        # 形态本身仍然可辨认：脱敏不是把错误整段吞掉
        assert any(
            "Permission denied" in entry["error"] or "s3://bucket" in entry["error"]
            for entry in entries
        )
    finally:
        _cleanup_job(app_module, job_id)


def test_s3_backend_delete_prefix_uses_listing_and_reports_failures():
    """S3 后端：有 list 能力时按列举批删，失败逐条进 DeleteReport；exists 恒为 None。"""

    class _FakeClient:
        def __init__(self):
            self.deleted = []

        def list_files(self, prefix):
            return [
                {"key": f"{prefix}/output.zip"},
                f"{prefix}/metadata.json",
                f"{prefix}/bad.zip",
            ]

        def delete_file(self, file_key):
            if file_key.endswith("bad.zip"):
                raise RuntimeError("access denied")
            self.deleted.append(file_key)

        def read_file(self, file_key):
            return b"{}"

        def generate_presigned_url(self, key, expire_time=3600):
            return f"https://s3.example/{key}"

    client = _FakeClient()
    backend = S3Backend(client=client)

    report = backend.delete_prefix("skills/u1/j1")
    assert report.backend == "s3"
    assert report.deleted == 2
    assert [target for target, _err in report.failed] == ["skills/u1/j1/bad.zip"]
    assert f"skills/u1/j1/bad.zip" not in client.deleted

    # 三态语义：S3 无可用 head/list 能力时，存在性一律“未知”，不得当缺失
    assert backend.exists("skills/u1/j1/output.zip") is None
    assert backend.exists("../etc/passwd") is False


def test_s3_backend_prefix_falls_back_to_known_files():
    """无 list 能力时退化为布局固定文件名（字面量钉死，必须含 index.md）。"""

    class _NoListClient:
        def __init__(self):
            self.attempted = []

        def delete_file(self, file_key):
            self.attempted.append(file_key)

    client = _NoListClient()
    backend = S3Backend(client=client)

    report = backend.delete_prefix("skills/u1/j1")
    assert report.deleted == 3
    assert set(client.attempted) == {
        "skills/u1/j1/output.zip",
        "skills/u1/j1/metadata.json",
        "skills/u1/j1/index.md",
    }


def test_s3_backend_delete_counts_absent_separately():
    """SDK 报告对象不存在时记入 absent，不算 deleted（避免统计虚高）。"""

    class _Client:
        def delete_file(self, file_key):
            if file_key.endswith("missing.zip"):
                return {"status": "not_found"}
            return None

    backend = S3Backend(client=_Client())
    report = backend.delete(["skills/u1/j1/a.zip", "skills/u1/j1/missing.zip"])
    assert report.deleted == 1
    assert report.absent == 1
    assert report.failed == []


def test_local_port_delete_prefix_is_idempotent():
    """前缀不存在时删除返回空报告，不抛错（幂等）。"""
    port = get_storage()
    owner = _owner("idem")
    prefix = f"skills/{owner}/{_job_id('gone')}"
    try:
        report = port.delete_prefix(prefix)
        assert report.deleted == 0
        assert report.failed == []
        # 再删一次结果一致
        assert port.delete_prefix(prefix).deleted == 0
    finally:
        shutil.rmtree(_storage_root() / "skills" / owner, ignore_errors=True)
