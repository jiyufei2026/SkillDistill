"""boto3 S3 兼容后端单元测试（离线，注入假 client，不触网、不依赖 MinIO）。"""

import io
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests" / "stubs"))
sys.path.insert(0, str(REPO_ROOT / "src"))

from storage.port import InvalidStorageKey  # noqa: E402
from storage.s3_boto_backend import BotoS3Backend  # noqa: E402


class _NotFound(Exception):
    def __init__(self, code="404", status=404, message=None):
        super().__init__(message or code)
        err = {"Code": code, **({"Message": message} if message else {})}
        self.response = {"Error": err, "ResponseMetadata": {"HTTPStatusCode": status}}


class FakeClient:
    def __init__(self, existing=(), head_error=None):
        self.existing, self.head_error, self.calls = set(existing), head_error, []
        self.list_error = self.page_size = None

    def head_object(self, **kw):
        self.calls.append(("head_object", kw))
        if self.head_error:
            raise self.head_error
        if kw["Key"] not in self.existing:
            raise _NotFound("NoSuchKey")
        return {}

    def put_object(self, **kw):
        self.calls.append(("put_object", kw))
        self.existing.add(kw["Key"])

    def get_object(self, **kw):
        self.calls.append(("get_object", kw))
        if kw["Key"] not in self.existing:
            raise _NotFound("NoSuchKey")
        return {"Body": io.BytesIO(b"payload")}

    def generate_presigned_url(self, ClientMethod, Params=None, ExpiresIn=3600):
        self.calls.append(("presign", {"ClientMethod": ClientMethod, "Params": Params, "ExpiresIn": ExpiresIn}))
        return f"https://minio.test/{Params['Bucket']}/{Params['Key']}"

    def delete_object(self, **kw):
        self.calls.append(("delete_object", kw))
        self.existing.discard(kw["Key"])

    def list_objects_v2(self, **kw):
        self.calls.append(("list_objects_v2", kw))
        if self.list_error:
            raise self.list_error
        prefix = kw.get("Prefix", "")
        keys = sorted(k for k in self.existing if k.startswith(prefix))
        start = int(kw.get("ContinuationToken") or 0)
        size = self.page_size or len(keys) or 1
        page = keys[start:start + size]
        truncated = start + size < len(keys)
        result = {"Contents": [{"Key": k} for k in page], "IsTruncated": truncated}
        if truncated:
            result["NextContinuationToken"] = str(start + size)
        return result


def test_exists_three_states_and_invalid_key():
    client = FakeClient(existing={"skills/u1/j1/output.zip"})
    backend = BotoS3Backend(client=client, bucket="bucket")
    assert backend.exists("skills/u1/j1/output.zip") is True
    assert backend.exists("skills/u1/j1/missing.zip") is False
    assert backend.exists("../etc/passwd") is False
    assert ("head_object", {"Bucket": "bucket", "Key": "skills/u1/j1/output.zip"}) in client.calls
    broken = BotoS3Backend(client=FakeClient(head_error=RuntimeError("timeout")), bucket="bucket")
    assert broken.exists("skills/u1/j1/output.zip") is None
    # 客户端根本没有 head 能力时才报“未知”
    assert BotoS3Backend(client=object(), bucket="bucket").exists("skills/u1/j1/output.zip") is None


def test_put_get_url_call_parameters():
    key = "skills/u1/j1/output.zip"
    client = FakeClient(existing={key})
    backend = BotoS3Backend(client=client, bucket="bucket")
    assert backend.put(key, b"PK", "application/zip") == key
    assert ("put_object", {"Bucket": "bucket", "Key": key, "Body": b"PK",
                           "ContentType": "application/zip"}) in client.calls
    assert backend.get(key) == b"payload"
    assert ("get_object", {"Bucket": "bucket", "Key": key}) in client.calls
    assert backend.get("skills/u1/j1/missing.zip") is None
    assert backend.url(key, expire=120) == f"https://minio.test/bucket/{key}"
    assert ("presign", {"ClientMethod": "get_object", "Params": {"Bucket": "bucket", "Key": key},
                        "ExpiresIn": 120}) in client.calls
    assert backend.url("bad", expire=120) is None


@pytest.mark.parametrize("bad_key", ["/skills/u/j/f", "skills/u/../v/f", "skills/u/j", "other/u/j/f"])
def test_invalid_key_rejected_without_client_calls(bad_key):
    client = FakeClient()
    backend = BotoS3Backend(client=client, bucket="bucket")
    with pytest.raises(InvalidStorageKey):
        backend.put(bad_key, b"x")
    assert backend.get(bad_key) is None
    assert backend.exists(bad_key) is False
    report = backend.delete([bad_key])
    assert report.deleted == 0 and [target for target, _ in report.failed] == [bad_key]
    assert client.calls == []


@pytest.mark.parametrize("bad_prefix", ["", "skills", "skills/u", "skills/u/../v", "/skills/u/j"])
def test_invalid_prefix_rejected_without_client_calls(bad_prefix):
    client = FakeClient()
    backend = BotoS3Backend(client=client, bucket="bucket")
    with pytest.raises(InvalidStorageKey):
        backend.delete_prefix(bad_prefix)
    assert client.calls == []


def test_delete_counts_absent_and_delete_prefix_lists():
    client = FakeClient(existing={"skills/u1/j1/output.zip", "skills/u1/j1/metadata.json",
                                  "skills/u1/j1/index.md", "skills/u2/j2/output.zip"})
    client.page_size = 1
    backend = BotoS3Backend(client=client, bucket="bucket")
    report = backend.delete(["skills/u1/j1/output.zip", "skills/u1/j1/absent.zip",
                             "skills/u1/j1/output.zip"])
    assert report.backend == "s3"
    assert report.deleted == 1 and report.absent == 1 and report.failed == []
    assert ("delete_object", {"Bucket": "bucket", "Key": "skills/u1/j1/output.zip"}) in client.calls
    assert not any(call == "delete_object" and kw["Key"].endswith("absent.zip") for call, kw in client.calls)
    client.calls.clear()
    report = backend.delete_prefix("skills/u1/j1")
    assert report.deleted == 2 and report.failed == []
    list_calls = [kw for call, kw in client.calls if call == "list_objects_v2"]
    assert list_calls[0] == {"Bucket": "bucket", "Prefix": "skills/u1/j1/"}
    assert list_calls[1]["ContinuationToken"] == "1"
    assert "skills/u1/j1/metadata.json" not in client.existing
    assert "skills/u1/j1/index.md" not in client.existing
    assert "skills/u2/j2/output.zip" in client.existing


def test_exists_403_5xx_and_text_404_are_unknown():
    key = "skills/u1/j1/output.zip"
    for err in (
        _NotFound("AccessDenied", 403, "RequestId req-404-abc"),
        _NotFound("InternalError", 502, "502 Bad Gateway: not found"),
        RuntimeError("connect http://minio:4040/books failed"),
    ):
        assert BotoS3Backend(client=FakeClient(head_error=err), bucket="b").exists(key) is None


def test_exists_returns_none_when_client_build_fails(monkeypatch):
    import storage.s3_boto_backend as boto_mod

    def boom():
        raise ModuleNotFoundError("No module named 'boto3'")

    monkeypatch.setattr(boto_mod, "_client_singleton", None)
    monkeypatch.setattr(boto_mod, "_build_boto3_client", boom)
    assert BotoS3Backend(bucket="bucket").exists("skills/u1/j1/output.zip") is None


def test_delete_prefix_list_failure_is_reported():
    client = FakeClient()
    client.list_error = RuntimeError("AccessDenied")
    report = BotoS3Backend(client=client, bucket="bucket").delete_prefix("skills/u1/j1")
    assert report.deleted == 0 and report.failed == [("skills/u1/j1", "RuntimeError: AccessDenied")]
    assert not any(call == "delete_object" for call, _ in client.calls)


def test_bucket_required_when_env_missing(monkeypatch):
    monkeypatch.delenv("S3_BUCKET", raising=False)
    with pytest.raises(RuntimeError):
        BotoS3Backend(client=FakeClient(), bucket="")


def test_get_storage_uses_boto_only_when_endpoint_configured(monkeypatch):
    import storage.port as port
    import storage.s3_boto_backend as boto_mod
    import storage.s3_storage as old_mod

    monkeypatch.setattr(old_mod, "S3Backend", lambda: "old-s3")
    monkeypatch.setattr(boto_mod, "BotoS3Backend", lambda: "boto-s3")
    monkeypatch.setenv("USE_LOCAL_STORAGE", "false")
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)
    assert port.get_storage() == "old-s3"
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://127.0.0.1:9000")
    assert port.get_storage() == "boto-s3"
    monkeypatch.setenv("USE_LOCAL_STORAGE", "true")
    assert isinstance(port.get_storage(), old_mod.LocalBackend)
