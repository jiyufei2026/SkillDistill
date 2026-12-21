"""标准 S3 兼容对象存储后端（boto3 版，配置 `S3_ENDPOINT_URL` 时启用，清掉即回滚）。

配置项：`S3_BUCKET`、`S3_ACCESS_KEY`、`S3_SECRET_KEY`、`S3_REGION`（默认 us-east-1）、
`S3_PATH_STYLE`（默认 true，MinIO 需要 path-style）。

`exists()` 用 `head_object` 给出确定三态：True 存在；False 不存在或 key 不合规；
None 仅在后端无 head 能力或非 404 探测错误无法判定时返回，调用方不得当成 missing。
"""

from __future__ import annotations

import os
from typing import Optional, Sequence

from storage.port import (
    BACKEND_S3, DeleteReport, InvalidStorageKey, mask_key, validate_key, validate_prefix,
)
from storage.s3_storage import safe_log

_client_singleton = None
_FALSE_VALUES = ("0", "false", "no", "off")


def _build_boto3_client():
    """按环境变量创建 boto3 S3 客户端；延迟导入 boto3，离线测试无需安装。"""
    endpoint = (os.getenv("S3_ENDPOINT_URL") or "").strip()
    if not endpoint:
        raise RuntimeError("S3_ENDPOINT_URL is required for BotoS3Backend")
    import boto3
    from botocore.config import Config
    path_style = os.getenv("S3_PATH_STYLE", "true").strip().lower() not in _FALSE_VALUES
    kwargs = {
        "endpoint_url": endpoint,
        "region_name": (os.getenv("S3_REGION") or "us-east-1").strip(),
        "config": Config(s3={"addressing_style": "path" if path_style else "virtual"}),
    }
    for env_name, arg_name in (
        ("S3_ACCESS_KEY", "aws_access_key_id"), ("S3_SECRET_KEY", "aws_secret_access_key"),
    ):
        value = (os.getenv(env_name) or "").strip()
        if value:
            kwargs[arg_name] = value
    return boto3.client("s3", **kwargs)

def _is_missing_error(error: Exception) -> bool:
    """仅“对象不存在”为 True；403/5xx 与文本中的数字巧合一律不算 missing。"""
    response = getattr(error, "response", None)
    if isinstance(response, dict) and response:
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        code = str((response.get("Error") or {}).get("Code") or "")
        if status == 403 or (isinstance(status, int) and status >= 500):
            return False
        return status == 404 or code in ("404", "NoSuchKey", "NotFound")
    # 非 botocore 结构化异常只认明确的缺失错误类型名，不做子串匹配
    return type(error).__name__ in ("NoSuchKey", "NotFound")

class BotoS3Backend:
    """`StoragePort` 的 boto3 实现；客户端可注入（离线测试用假 client，不触网）。"""
    backend = BACKEND_S3
    def __init__(self, client=None, bucket=None):
        raw_bucket = os.getenv("S3_BUCKET") if bucket is None else bucket
        self._bucket = (raw_bucket or "").strip()
        if not self._bucket:
            raise RuntimeError("S3_BUCKET is required for BotoS3Backend")
        self._client = client
    @property
    def client(self):
        global _client_singleton
        if self._client is None:
            if _client_singleton is None:
                _client_singleton = _build_boto3_client()
                safe_log("[S3Storage] Initialized boto3 S3 client (endpoint configured)")
            self._client = _client_singleton
        return self._client
    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        validate_key(key)
        self.client.put_object(Bucket=self._bucket, Key=key, Body=data, ContentType=content_type)
        safe_log(f"[S3Storage] put key={mask_key(key)} bytes={len(data)}")
        return key
    def get(self, key: str) -> Optional[bytes]:
        try:
            validate_key(key)
            response = self.client.get_object(Bucket=self._bucket, Key=key)
            body = response.get("Body") if isinstance(response, dict) else None
            return body.read() if hasattr(body, "read") else body
        except Exception as e:
            safe_log(f"[S3Storage] get failed key={mask_key(key)} error={type(e).__name__}")
            return None
    def exists(self, key: str) -> Optional[bool]:
        try:
            validate_key(key)
        except InvalidStorageKey:
            return False
        try:
            head = getattr(self.client, "head_object", None)
        except Exception as e:
            safe_log(f"[S3Storage] exists client failed key={mask_key(key)} error={type(e).__name__}")
            return None
        if not callable(head):
            return None
        try:
            head(Bucket=self._bucket, Key=key)
            return True
        except Exception as e:
            if _is_missing_error(e):
                return False
            safe_log(f"[S3Storage] exists failed key={mask_key(key)} error={type(e).__name__}")
            return None
    def url(self, key: str, expire: int = 3600) -> Optional[str]:
        try:
            validate_key(key)
            url = self.client.generate_presigned_url(
                ClientMethod="get_object", Params={"Bucket": self._bucket, "Key": key}, ExpiresIn=expire
            )
            safe_log(f"[S3Storage] Generated download URL (expires in {expire}s)")
            return url
        except Exception as e:
            safe_log(f"[S3Storage] url failed error={type(e).__name__}")
            return None
    def delete(self, keys: Sequence[str]) -> DeleteReport:
        report = DeleteReport(backend=self.backend)
        for key in dict.fromkeys(keys or ()):
            try:
                validate_key(key)
            except InvalidStorageKey as e:
                report.add_failure(key, f"invalid_key: {e}")
                continue
            try:
                if self.exists(key) is False:  # DeleteObject 幂等，先 head 区分 absent
                    report.absent += 1
                else:
                    self.client.delete_object(Bucket=self._bucket, Key=key)
                    report.deleted += 1
            except Exception as e:
                if _is_missing_error(e):
                    report.absent += 1
                else:
                    report.add_failure(key, f"{type(e).__name__}: {e}")
                    safe_log(f"[S3Storage] delete failed key={mask_key(key)} error={type(e).__name__}")
        return report
    def delete_prefix(self, prefix: str) -> DeleteReport:
        """ListObjectsV2 分页列出前缀下全部对象后逐个删除；失败项进 failed 报告。

        先完整列举再删除：避免列举中途失败时删了一半、且分页游标不受删除影响；
        不再依赖固定文件名清单（未配 endpoint 的旧路径见 s3_storage.S3Backend）。
        """
        validate_prefix(prefix)
        report = DeleteReport(backend=self.backend)
        full_prefix = prefix + "/"
        keys, token, seen_tokens = [], None, set()
        while True:
            params = {"Bucket": self._bucket, "Prefix": full_prefix}
            if token:
                params["ContinuationToken"] = token
            try:
                payload = self.client.list_objects_v2(**params)
            except Exception as e:
                report.add_failure(prefix, f"{type(e).__name__}: {e}")
                safe_log(
                    f"[Storage][delete] backend=s3 op=list prefix={mask_key(prefix)} "
                    f"error={type(e).__name__}"
                )
                return report
            contents = payload.get("Contents") if isinstance(payload, dict) else []
            keys.extend(
                item["Key"] for item in (contents or [])
                if isinstance(item, dict)
                and isinstance(item.get("Key"), str)
                and item["Key"].startswith(full_prefix)
            )
            next_token = payload.get("NextContinuationToken") if isinstance(payload, dict) else None
            if not isinstance(payload, dict) or not payload.get("IsTruncated") or not next_token:
                break
            if next_token in seen_tokens:
                # 分页未推进：不能只删已列出的首页后当成清理成功
                report.add_failure(prefix, "repeated_continuation_token")
                safe_log(
                    f"[Storage][delete] backend=s3 op=list prefix={mask_key(prefix)} "
                    f"error=repeated_continuation_token"
                )
                return report
            seen_tokens.add(next_token)
            token = next_token
        if keys:
            report.merge(self.delete(keys))
        return report
