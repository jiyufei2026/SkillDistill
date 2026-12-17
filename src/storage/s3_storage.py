"""
S3 Object Storage Service for PDF2Skills.

Provides persistent file storage using S3-compatible object storage,
replacing the volatile /tmp directory for long-term data retention.

Storage structure in S3 bucket:
  skills/{user_id}/{job_id}/metadata.json  - Skill metadata
  skills/{user_id}/{job_id}/output.zip     - Generated skills ZIP
  skills/{user_id}/{job_id}/index.md       - Skills index file
  uploads/{user_id}/{job_id}/{filename}    - Original uploaded PDF/EPUB
"""

import json
import os
import shutil
from pathlib import Path
from typing import Optional

from coze_coding_dev_sdk.s3 import S3SyncStorage


def _use_local_storage() -> bool:
    """Check if we should use local filesystem instead of S3."""
    return os.getenv("USE_LOCAL_STORAGE", "false").lower() == "true"


def _local_storage_root() -> Path:
    """Get the local storage root directory."""
    root = Path(os.getenv("LOCAL_DATA_DIR", "data")) / "storage"
    root.mkdir(parents=True, exist_ok=True)
    return root


def safe_log(msg: str) -> None:
    """Log safely, ignoring BrokenPipeError."""
    try:
        from app import app
        app.logger.info(msg)
    except (BrokenPipeError, OSError):
        pass
    except Exception:
        try:
            print(msg, flush=True)
        except Exception:
            pass


def _mask_key(key: str) -> str:
    """日志脱敏：key 的 user 段形如 `user_+8613800138000_ab12cd34`，只保留首尾各 4 个字符。"""
    parts = str(key or "").split("/")
    if len(parts) >= 3 and parts[1]:
        uid = parts[1]
        parts[1] = "****" if len(uid) <= 8 else f"{uid[:4]}****{uid[-4:]}"
    return "/".join(parts)


# Module-level singleton
_storage_instance: Optional[S3SyncStorage] = None


def get_s3_storage() -> S3SyncStorage:
    """Get or create the S3SyncStorage singleton instance."""
    global _storage_instance
    if _storage_instance is None:
        _storage_instance = S3SyncStorage(
            endpoint_url=os.getenv("COZE_BUCKET_ENDPOINT_URL"),
            access_key="",
            secret_key="",
            bucket_name=os.getenv("COZE_BUCKET_NAME"),
            region="cn-beijing",
        )
        safe_log("[S3Storage] Initialized S3SyncStorage client")
    return _storage_instance


def upload_job_outputs(user_id: str, job_id: str, output_dir: Path) -> dict:
    """
    Upload all job outputs to S3 after processing is complete.

    Args:
        user_id: User ID for organizing storage path
        job_id: Job ID for unique identification
        output_dir: Local directory containing job outputs

    Returns:
        dict with S3 keys for each uploaded file:
            {
                'zip_key': 'skills/xxx/yyy/output_a_b.zip',
                'metadata_key': 'skills/xxx/yyy/metadata_a_b.json',
                'index_key': 'skills/xxx/yyy/index_a_b.md' (optional)
            }
    """
    # Local mode: copy files to local storage directory
    if _use_local_storage():
        local_root = _local_storage_root()
        keys = {}

        zip_path = output_dir / "skills_output.zip"
        if zip_path.exists():
            dest = local_root / f"skills/{user_id}/{job_id}/output.zip"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(zip_path, dest)
            keys["zip_key"] = f"skills/{user_id}/{job_id}/output.zip"

        metadata_path = output_dir / "metadata.json"
        if metadata_path.exists():
            dest = local_root / f"skills/{user_id}/{job_id}/metadata.json"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(metadata_path, dest)
            keys["metadata_key"] = f"skills/{user_id}/{job_id}/metadata.json"

        safe_log(f"[LocalStorage] Job {job_id}: copied {len(keys)} files to local storage")
        return keys

    storage = get_s3_storage()
    keys = {}

    # Upload ZIP file
    zip_path = output_dir / "skills_output.zip"
    if zip_path.exists():
        with open(zip_path, "rb") as f:
            zip_key = storage.upload_file(
                file_content=f.read(),
                file_name=f"skills/{user_id}/{job_id}/output.zip",
                content_type="application/zip",
            )
        keys["zip_key"] = zip_key
        safe_log(f"[S3Storage] Uploaded ZIP: {_mask_key(zip_key)}")

    # Upload metadata.json
    metadata_path = output_dir / "metadata.json"
    if metadata_path.exists():
        with open(metadata_path, "r", encoding="utf-8") as f:
            metadata_content = json.load(f)
        metadata_bytes = json.dumps(metadata_content, ensure_ascii=False, indent=2).encode("utf-8")
        metadata_key = storage.upload_file(
            file_content=metadata_bytes,
            file_name=f"skills/{user_id}/{job_id}/metadata.json",
            content_type="application/json",
        )
        keys["metadata_key"] = metadata_key
        safe_log(f"[S3Storage] Uploaded metadata: {_mask_key(metadata_key)}")

    # Upload index.md
    index_path = output_dir / "index.md"
    if index_path.exists():
        with open(index_path, "rb") as f:
            index_key = storage.upload_file(
                file_content=f.read(),
                file_name=f"skills/{user_id}/{job_id}/index.md",
                content_type="text/markdown",
            )
        keys["index_key"] = index_key
        safe_log(f"[S3Storage] Uploaded index: {_mask_key(index_key)}")

    safe_log(f"[S3Storage] Job {job_id}: uploaded {len(keys)} files to S3")
    return keys


def upload_original_file(user_id: str, job_id: str, file_path: Path) -> Optional[str]:
    """
    Upload the original PDF/EPUB file to S3 for potential re-processing.

    Args:
        user_id: User ID
        job_id: Job ID
        file_path: Local path to the uploaded file

    Returns:
        S3 key of the uploaded file, or None if upload failed
    """
    if not file_path.exists():
        safe_log(f"[Storage] Original file not found: {file_path}")
        return None

    # Local mode: copy to local storage
    if _use_local_storage():
        local_root = _local_storage_root()
        filename = file_path.name
        dest = local_root / f"uploads/{user_id}/{job_id}/{filename}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file_path, dest)
        key = f"uploads/{user_id}/{job_id}/{filename}"
        safe_log(f"[LocalStorage] Copied original file: {_mask_key(key)}")
        return key

    storage = get_s3_storage()

    filename = file_path.name
    # Determine content type
    ext = file_path.suffix.lower()
    content_types = {
        ".pdf": "application/pdf",
        ".epub": "application/epub+zip",
    }
    content_type = content_types.get(ext, "application/octet-stream")

    with open(file_path, "rb") as f:
        key = storage.upload_file(
            file_content=f.read(),
            file_name=f"uploads/{user_id}/{job_id}/{filename}",
            content_type=content_type,
        )

    safe_log(f"[S3Storage] Uploaded original file: {_mask_key(key)}")
    return key


def generate_download_url(s3_key: str, expire_time: int = 86400) -> Optional[str]:
    """
    Generate a presigned URL for downloading a file from S3.

    Args:
        s3_key: S3 object key
        expire_time: URL expiration time in seconds (default: 24 hours)

    Returns:
        Presigned URL string, or None if generation failed
    """
    # Local mode: reuse the app's local download route
    if _use_local_storage():
        try:
            from flask import current_app, url_for

            # Flask 在首个请求之后禁止 add_url_rule，动态注册会破坏下载链路；
            # 这里直接复用 app.py 已注册的 /api/local-download/<path:filename> 路由
            if "local_download" not in current_app.view_functions:
                safe_log("[LocalStorage] local_download route is not registered")
                return None

            url = url_for("local_download", filename=s3_key)
            safe_log(f"[LocalStorage] Generated local download URL: {_mask_key(s3_key)}")
            return url
        except Exception as e:
            safe_log(f"[LocalStorage] Failed to generate local download URL: {e}")
            return None

    try:
        storage = get_s3_storage()
        url = storage.generate_presigned_url(key=s3_key, expire_time=expire_time)
        safe_log(f"[S3Storage] Generated download URL (expires in {expire_time}s)")
        return url
    except Exception as e:
        safe_log(f"[S3Storage] Failed to generate download URL: {e}")
        return None


def storage_object_exists(key: str) -> Optional[bool]:
    """
    Check whether an object exists in the storage backend.

    Args:
        key: Object key, e.g. skills/{user_id}/{job_id}/output.zip

    Returns:
        True  - object exists (local backend: exact `is_file()` check)
        False - object definitely does not exist (including keys that resolve
                outside the local storage root, which can never be a valid object)
        None  - existence cannot be determined (backend lacks head/list support,
                or the check itself failed). Callers must NOT treat None as
                "missing": keep the object as a candidate and log it.
    """
    if not key:
        return False

    # Local mode: exact check on the filesystem
    if _use_local_storage():
        try:
            root = _local_storage_root().resolve()
            path = (root / key).resolve()
            # key 可能来自数据库：越界 key 主动拒绝，且必须报 False（明确不存在），
            # 报 None 会被下游当成“存在性未知”继续签发下载地址（B1）。
            try:
                path.relative_to(root)
            except ValueError:
                # key 可能含 user_id（手机号形态），日志只记结论不记原文
                safe_log("[LocalStorage] exists rejected out-of-root key")
                return False
            return path.is_file()
        except Exception as e:
            safe_log(f"[LocalStorage] exists check failed: {type(e).__name__}")
            return None

    # S3 mode: S3SyncStorage has no head/list API verified against the bucket,
    # so a probe would need an extra trial download. Report "unknown".
    return None


def delete_job_files(s3_keys: list[str]) -> int:
    """
    Delete multiple files from S3.

    Args:
        s3_keys: List of S3 object keys to delete

    Returns:
        Number of successfully deleted files
    """
    # Local mode: delete from local filesystem
    if _use_local_storage():
        local_root = _local_storage_root()
        deleted = 0
        for key in s3_keys:
            try:
                path = local_root / key
                if path.exists():
                    path.unlink()
                    deleted += 1
                    safe_log(f"[LocalStorage] Deleted: {_mask_key(key)}")
            except Exception as e:
                safe_log(f"[LocalStorage] Failed to delete {_mask_key(key)}: {type(e).__name__}")
        return deleted

    storage = get_s3_storage()
    deleted = 0
    for key in s3_keys:
        try:
            storage.delete_file(file_key=key)
            deleted += 1
            safe_log(f"[S3Storage] Deleted: {_mask_key(key)}")
        except Exception as e:
            safe_log(f"[S3Storage] Failed to delete {_mask_key(key)}: {type(e).__name__}")
    return deleted


def read_metadata_from_s3(s3_key: str) -> Optional[dict]:
    """
    Read and parse metadata.json from S3.

    Args:
        s3_key: S3 object key for metadata.json

    Returns:
        Parsed metadata dict, or None if read failed
    """
    # Local mode: read from local filesystem
    if _use_local_storage():
        try:
            local_root = _local_storage_root()
            path = local_root / s3_key
            if not path.exists():
                return None
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            safe_log(f"[LocalStorage] Failed to read metadata from local: {e}")
            return None

    try:
        storage = get_s3_storage()
        data = storage.read_file(file_key=s3_key)
        return json.loads(data.decode("utf-8"))
    except Exception as e:
        safe_log(f"[S3Storage] Failed to read metadata from S3: {e}")
        return None
