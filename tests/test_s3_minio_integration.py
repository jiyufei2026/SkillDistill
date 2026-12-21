"""真实 MinIO 集成测试：需设置 S3_ENDPOINT_URL 与 S3_BUCKET，未设置时跳过。"""

import os
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (REPO_ROOT, REPO_ROOT / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from storage.s3_boto_backend import BotoS3Backend  # noqa: E402

S3_ENDPOINT_URL = (os.getenv("S3_ENDPOINT_URL") or "").strip()
S3_BUCKET = (os.getenv("S3_BUCKET") or "").strip()
pytestmark = pytest.mark.skipif(
    not (S3_ENDPOINT_URL and S3_BUCKET),
    reason="S3_ENDPOINT_URL/S3_BUCKET 未设置，跳过真实 MinIO 集成测试",
)


@pytest.fixture
def minio_backend(monkeypatch):
    import storage.s3_boto_backend as boto_mod

    monkeypatch.setattr(boto_mod, "_client_singleton", None)
    print(f"\n[MinIO-IT] endpoint={S3_ENDPOINT_URL} bucket={S3_BUCKET}", flush=True)
    return BotoS3Backend()


def _prefix():
    return f"skills/it{uuid.uuid4().hex[:10]}/job{uuid.uuid4().hex[:10]}"


def test_upload_download_and_exists_states(minio_backend):
    prefix = _prefix()
    key = f"{prefix}/output.zip"
    payload = b"PK\x03\x04 integration-payload\x00\xff"
    assert minio_backend.put(key, payload, "application/zip") == key
    assert minio_backend.get(key) == payload
    assert minio_backend.exists(key) is True
    assert minio_backend.exists(f"{prefix}/missing.zip") is False
    assert minio_backend.exists("invalid/key") is False
    print(f"[MinIO-IT] put/get/exists ok key={key}", flush=True)


def test_delete_prefix_removes_all_objects_and_missing_prefix_is_ok(minio_backend):
    prefix = _prefix()
    sibling = _prefix()
    keys = [f"{prefix}/output.zip", f"{prefix}/metadata.json", f"{prefix}/index.md"]
    for key in keys:
        minio_backend.put(key, b"data:" + key.encode(), "application/octet-stream")
    minio_backend.put(f"{sibling}/keep.txt", b"keep")

    report = minio_backend.delete_prefix(prefix)
    assert report.failed == [] and report.deleted == len(keys)
    for key in keys:
        assert minio_backend.exists(key) is False
    listing = minio_backend.client.list_objects_v2(Bucket=S3_BUCKET, Prefix=f"{prefix}/")
    assert listing.get("Contents", []) == []
    assert minio_backend.exists(f"{sibling}/keep.txt") is True

    empty = minio_backend.delete_prefix(_prefix())
    assert empty.failed == [] and empty.deleted == 0 and empty.absent == 0
    again = minio_backend.delete_prefix(prefix)
    assert again.failed == [] and again.deleted == 0
    print(f"[MinIO-IT] delete_prefix ok prefix={prefix}", flush=True)
