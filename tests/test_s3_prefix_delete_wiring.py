"""boto3 前缀真删、StoragePort 接线与 storage_gc 统计回归（离线假 client）。"""

import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests" / "stubs"))
sys.path.insert(0, str(REPO_ROOT / "src"))

from storage.port import DeleteReport, InvalidStorageKey  # noqa: E402
from storage.s3_boto_backend import BotoS3Backend  # noqa: E402


class _NotFound(Exception):
    def __init__(self, code="NoSuchKey", status=404):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class _FakeS3:
    """按 key 游标分页（删除已列页不影响下一页），可注入列举/删除失败。"""

    def __init__(self, objects=(), page_size=100, head_error=None,
                 list_error_on_call=None, delete_error_keys=()):
        self.objects = set(objects)
        self.page_size = page_size
        self.head_error = head_error
        self.list_error_on_call = list_error_on_call
        self.delete_error_keys = set(delete_error_keys)
        self.calls = []
        self.list_calls = 0

    def head_object(self, **kw):
        self.calls.append(("head_object", kw))
        if self.head_error:
            raise self.head_error
        if kw["Key"] not in self.objects:
            raise _NotFound()
        return {}

    def list_objects_v2(self, **kw):
        self.calls.append(("list_objects_v2", kw))
        self.list_calls += 1
        if self.list_error_on_call == self.list_calls:
            raise RuntimeError("list failed")
        prefix = kw.get("Prefix", "")
        token = kw.get("ContinuationToken")
        keys = sorted(k for k in self.objects if k.startswith(prefix) and (token is None or k > token))
        page = keys[: self.page_size]
        truncated = len(keys) > len(page)
        result = {"Contents": [{"Key": k} for k in page], "IsTruncated": truncated}
        if truncated:
            result["NextContinuationToken"] = page[-1]
        return result

    def delete_object(self, **kw):
        self.calls.append(("delete_object", kw))
        key = kw["Key"]
        if key in self.delete_error_keys:
            raise RuntimeError(f"delete boom: {key}")
        self.objects.discard(key)
        return {}


def test_boto_delete_prefix_paginates_all_pages():
    keys = {f"skills/u1/j1/{name}" for name in ("output.zip", "metadata.json", "index.md", "a.md", "b.md")}
    client = _FakeS3(objects=keys | {"skills/u2/j2/keep.zip"}, page_size=2)
    report = BotoS3Backend(client=client, bucket="bucket").delete_prefix("skills/u1/j1")

    assert report.backend == "s3"
    assert report.deleted == 5 and report.absent == 0 and report.failed == []
    assert client.objects == {"skills/u2/j2/keep.zip"}, "不得误删兄弟前缀对象"
    list_kwargs = [kw for call, kw in client.calls if call == "list_objects_v2"]
    assert len(list_kwargs) == 3
    assert "ContinuationToken" not in list_kwargs[0]
    assert all(kw["Prefix"] == "skills/u1/j1/" for kw in list_kwargs)


def test_boto_delete_prefix_list_failure_mid_pagination_reports_prefix():
    objects = {"skills/u1/j1/a", "skills/u1/j1/b", "skills/u1/j1/c"}
    client = _FakeS3(objects=objects, page_size=2, list_error_on_call=2)
    report = BotoS3Backend(client=client, bucket="bucket").delete_prefix("skills/u1/j1")

    assert report.deleted == 0, "列举中途失败不做半截删除，整体留给重试"
    assert report.failed == [("skills/u1/j1", "RuntimeError: list failed")]
    assert client.objects == objects
    assert not any(call == "delete_object" for call, _ in client.calls)


def test_boto_delete_prefix_repeated_continuation_token_fails_without_delete():
    class _RepeatingTokenClient:
        def __init__(self):
            self.calls = []

        def list_objects_v2(self, **kw):
            self.calls.append(("list_objects_v2", kw))
            return {"Contents": [{"Key": "skills/u1/j1/a"}],
                    "IsTruncated": True, "NextContinuationToken": "stuck"}

        def delete_object(self, **kw):
            self.calls.append(("delete_object", kw))
            return {}

    client = _RepeatingTokenClient()
    report = BotoS3Backend(client=client, bucket="bucket").delete_prefix("skills/u1/j1")

    assert report.deleted == 0 and report.absent == 0
    assert [target for target, _ in report.failed] == ["skills/u1/j1"]
    assert "repeated_continuation_token" in report.failed[0][1]
    assert not any(call == "delete_object" for call, _ in client.calls), "重复 token 不得半截删除"


def test_boto_delete_prefix_delete_failure_mid_way_collects_failed_key():
    client = _FakeS3(objects={"skills/u1/j1/a", "skills/u1/j1/b", "skills/u1/j1/c"},
                     page_size=2, delete_error_keys={"skills/u1/j1/b"})
    report = BotoS3Backend(client=client, bucket="bucket").delete_prefix("skills/u1/j1")

    assert report.deleted == 2
    assert [target for target, _ in report.failed] == ["skills/u1/j1/b"]
    assert "delete boom" in report.failed[0][1]
    assert client.objects == {"skills/u1/j1/b"}


@pytest.mark.parametrize("bad_prefix", ["", "skills", "skills/u", "skills/u/../v", "/skills/u/j", None])
def test_boto_delete_prefix_rejects_empty_and_invalid_prefix(bad_prefix):
    client = _FakeS3()
    with pytest.raises(InvalidStorageKey):
        BotoS3Backend(client=client, bucket="bucket").delete_prefix(bad_prefix)
    assert client.calls == []


def test_boto_delete_prefix_empty_result_is_noop():
    client = _FakeS3()
    report = BotoS3Backend(client=client, bucket="bucket").delete_prefix("skills/u1/j1")
    assert report.deleted == 0 and report.absent == 0 and report.failed == []
    assert [call for call, _ in client.calls] == ["list_objects_v2"]


class _NoHeadClient:
    """有 delete_object 但没有 head_object：exists 必须报未知而不是缺失。"""

    def __init__(self):
        self.deleted = []

    def delete_object(self, **kw):
        self.deleted.append(kw["Key"])
        return {}


def test_exists_none_is_not_missing_during_delete():
    key = "skills/u1/j1/output.zip"
    no_head = _NoHeadClient()
    for client in (
        _FakeS3(objects={key}, head_error=RuntimeError("head timeout")),
        no_head,
    ):
        backend = BotoS3Backend(client=client, bucket="bucket")
        assert backend.exists(key) is None
        report = backend.delete([key])
        assert report.deleted == 1 and report.absent == 0 and report.failed == []
    assert no_head.deleted == [key]


class _FakePort:
    backend = "s3"

    def __init__(self):
        self.calls = []

    def put(self, key, data, content_type="application/octet-stream"):
        self.calls.append(("put", key, content_type))
        return key

    def get(self, key):
        return b'{"skills": []}'

    def exists(self, key):
        self.calls.append(("exists", key))
        return None

    def url(self, key, expire=3600):
        return f"https://minio.test/bucket/{key}?expire={expire}"

    def delete(self, keys):
        return DeleteReport(backend=self.backend, deleted=len(keys))

    def delete_prefix(self, prefix):
        return DeleteReport(backend=self.backend, deleted=2,
                            failed=[(f"{prefix}/bad", "RuntimeError: access denied")])


def test_thin_wrappers_delegate_to_storage_port(monkeypatch, tmp_path):
    import storage.s3_storage as old_mod

    port = _FakePort()
    monkeypatch.setattr(old_mod, "get_storage", lambda: port)
    key = "skills/u1/j1/output.zip"

    assert old_mod.storage_object_exists(key) is None
    assert old_mod.delete_job_files([key]) == 1
    report = old_mod.delete_job_prefix("skills/u1/j1")
    assert report.deleted == 2 and report.failed[0][0] == "skills/u1/j1/bad"
    assert old_mod.generate_download_url(key, expire_time=60).endswith("expire=60")
    assert old_mod.read_metadata_from_s3(key) == {"skills": []}

    original = tmp_path / "book.pdf"
    original.write_bytes(b"%PDF-1.4")
    assert old_mod.upload_original_file("u1", "j1", original) == "uploads/u1/j1/book.pdf"

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "skills_output.zip").write_bytes(b"PK")
    (out_dir / "metadata.json").write_text("{}", encoding="utf-8")
    keys = old_mod.upload_job_outputs("u1", "j1", out_dir)
    assert keys == {"zip_key": "skills/u1/j1/output.zip",
                    "metadata_key": "skills/u1/j1/metadata.json"}
    assert ("exists", key) in port.calls


def _load_gc():
    spec = importlib.util.spec_from_file_location(
        "storage_gc_wiring_under_test", REPO_ROOT / "scripts" / "storage_gc.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_storage_gc_prefix_report_stats_and_exit_unchanged(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("USE_LOCAL_STORAGE", "true")
    gc = _load_gc()
    job_dir = tmp_path / "storage" / "skills" / "owner1" / "job1"
    job_dir.mkdir(parents=True)
    (job_dir / "output.zip").write_bytes(b"PK")
    old = time.time() - 48 * 3600
    os.utime(job_dir, (old, old))
    monkeypatch.setattr(gc, "_db_job_ids", lambda: set())

    monkeypatch.setattr(gc, "get_storage", lambda: _FakePort())
    code = gc.main(["--apply"])
    out = capsys.readouterr().out
    assert code == gc.EXIT_FAILURES
    assert "deleted=2" in out and "failed=1" in out

    class _CleanPort(_FakePort):
        def delete_prefix(self, prefix):
            return DeleteReport(backend="s3", deleted=2)

    monkeypatch.setattr(gc, "get_storage", lambda: _CleanPort())
    code = gc.main(["--apply"])
    out = capsys.readouterr().out
    assert code == gc.EXIT_OK
    assert "deleted=2" in out and "failed=0" in out
