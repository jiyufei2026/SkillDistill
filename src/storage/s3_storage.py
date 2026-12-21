"""
S3 / 本地对象存储后端（阶段 4 切片 3，见 docs/storage-consistency.md §2）。

同一套 `StoragePort` 接口的两个实现：

  skills/{user_id}/{job_id}/output.zip   - 生成的技能包
  skills/{user_id}/{job_id}/metadata.json
  skills/{user_id}/{job_id}/index.md     - 技能索引（随包上传，删除走前缀）
  uploads/{user_id}/{job_id}/{filename}  - 原始上传文件

下面的 6 个模块级函数是历史调用点的薄包装（app.py 与既有用例仍按函数名
patch），内部统一转给 `get_storage()`，本模块不再自行判断后端类型或直接
调用 SDK；下一阶段可以整体删掉。

`exists()` 的三态语义保持不变：None 表示后端无法判断存在性，调用方不得
当成 missing。未配置 `S3_ENDPOINT_URL` 的旧 `S3Backend` 恒返回 None；配置后
由 `BotoS3Backend` 用 head 给出 True / False / None。
"""

import logging
import os
import shutil
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from storage.port import (
    BACKEND_LOCAL,
    BACKEND_S3,
    DeleteReport,
    InvalidStorageKey,
    get_storage,
    is_safe_segment,
    local_storage_root,
    mask_key,
    read_json,
    use_local_storage,
    validate_key,
    validate_prefix,
)

# 前缀删除在 S3 无 list 能力时的退化清单：布局里固定文件名（含 index.md）
KNOWN_OUTPUT_FILES = ("output.zip", "metadata.json", "index.md")


def safe_log(msg: str) -> None:
    """Log safely, ignoring BrokenPipeError.

    只有在 Flask 应用已被导入时才走它的 logger；独立脚本（如
    scripts/storage_gc.py）不能为了打一条日志反向 import app，那会触发
    启动期 DB 恢复、密钥落盘等副作用。
    """
    try:
        app_module = sys.modules.get("app")
        if app_module is not None:
            app_module.app.logger.info(msg)
        else:
            logging.getLogger("storage").info(msg)
    except (BrokenPipeError, OSError):
        pass
    except Exception:
        try:
            print(msg, flush=True)
        except Exception:
            pass


def _mask_key(key: str) -> str:
    """历史私有名保留：与 `storage.port.mask_key` 同一实现。"""
    return mask_key(key)


def _use_local_storage() -> bool:
    """历史私有名保留：与 `storage.port.use_local_storage` 同一实现。"""
    return use_local_storage()


def _local_storage_root() -> Path:
    """历史私有名保留：与 `storage.port.local_storage_root` 同一实现。"""
    return local_storage_root()


# Module-level singleton（旧 SDK 客户端；仅未配置 S3_ENDPOINT_URL 的旧路径使用）
_storage_instance: Optional[object] = None


def get_s3_storage():
    """Get or create the legacy S3SyncStorage singleton instance.

    延迟 import：模块本身不依赖 coze SDK，配置 `S3_ENDPOINT_URL` 走 boto3
    后端时这条旧路径完全不会触发。
    """
    global _storage_instance
    if _storage_instance is None:
        from coze_coding_dev_sdk.s3 import S3SyncStorage

        _storage_instance = S3SyncStorage(
            endpoint_url=os.getenv("COZE_BUCKET_ENDPOINT_URL"),
            access_key="",
            secret_key="",
            bucket_name=os.getenv("COZE_BUCKET_NAME"),
            region="cn-beijing",
        )
        safe_log("[S3Storage] Initialized S3SyncStorage client")
    return _storage_instance


def _is_missing_error(error: Exception) -> bool:
    """对象本就不存在（删除幂等）与真正的删除失败要区分开。"""
    text = f"{type(error).__name__}: {error}".lower()
    return any(token in text for token in ("nosuchkey", "not found", "404"))


def _delete_result_absent(result) -> bool:
    """SDK 显式报告「对象不存在」时返回 True；无法判定时按已删处理。

    S3 的 DeleteObject 对不存在的 key 也返回成功，把这种调用算成 deleted 会
    让统计虚高（GC/运维按数字判断清理效果），因此单独记到 `absent`。
    """
    if result is False:
        return True
    if isinstance(result, dict):
        if result.get("deleted") is False:
            return True
        return str(result.get("status") or "").lower() in (
            "not_found",
            "notfound",
            "absent",
        )
    return getattr(result, "deleted", None) is False


class LocalBackend:
    """本地对象存储：`LOCAL_DATA_DIR/storage` 下按 key 落盘。"""

    backend = BACKEND_LOCAL

    def __init__(self, root: Optional[Path] = None):
        # 构造时 resolve 一次：避免运行期 cwd 变化导致读写不同目录
        self._root = (Path(root) if root is not None else local_storage_root()).resolve()

    @property
    def root(self) -> Path:
        return self._root

    def _path(self, key: str) -> Path:
        validate_key(key)
        path = (self._root / key).resolve()
        try:
            path.relative_to(self._root)
        except ValueError as e:
            raise InvalidStorageKey("key escapes storage root") from e
        return path

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(path.name + ".tmp")
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            # 先写临时文件再原子替换：进程中途退出不会留下半截对象
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        safe_log(f"[LocalStorage] put key={_mask_key(key)} bytes={len(data)}")
        return key

    def get(self, key: str) -> Optional[bytes]:
        try:
            path = self._path(key)
        except InvalidStorageKey:
            safe_log(f"[LocalStorage] get invalid_key key={_mask_key(key)}")
            return None
        try:
            return path.read_bytes() if path.is_file() else None
        except OSError as e:
            safe_log(f"[LocalStorage] get failed key={_mask_key(key)} error={type(e).__name__}")
            return None

    def exists(self, key: str) -> Optional[bool]:
        try:
            path = self._path(key)
        except InvalidStorageKey:
            # 越界/不合规 key 是“明确不存在”，报 None 会被下游当成未知继续签发地址
            safe_log("[LocalStorage] exists rejected invalid key")
            return False
        try:
            return path.is_file()
        except OSError:
            return None

    def url(self, key: str, expire: int = 3600) -> Optional[str]:
        try:
            from flask import current_app, url_for

            # Flask 在首个请求之后禁止 add_url_rule，动态注册会破坏下载链路；
            # 这里直接复用 app.py 已注册的 /api/local-download/<path:filename> 路由
            if "local_download" not in current_app.view_functions:
                safe_log("[LocalStorage] local_download route is not registered")
                return None
            return url_for("local_download", filename=key)
        except Exception as e:
            safe_log(f"[LocalStorage] url failed error={type(e).__name__}")
            return None

    def delete(self, keys: Sequence[str]) -> DeleteReport:
        report = DeleteReport(backend=self.backend)
        for key in dict.fromkeys(keys or ()):  # 去重且保序
            try:
                path = self._path(key)
                if path.is_file():
                    path.unlink()
                    report.deleted += 1
                else:
                    report.absent += 1
            except InvalidStorageKey as e:
                report.add_failure(key, f"invalid_key: {e}")
                safe_log(f"[LocalStorage] delete invalid_key key={_mask_key(key)}")
            except OSError as e:
                report.add_failure(key, f"{type(e).__name__}: {e}")
                safe_log(f"[LocalStorage] delete failed key={_mask_key(key)} error={type(e).__name__}")
        return report

    def delete_prefix(self, prefix: str) -> DeleteReport:
        """按前缀删除目录；前缀不存在视为成功（幂等），并清掉空目录（修 S13）。"""
        validate_prefix(prefix)
        report = DeleteReport(backend=self.backend)
        path = (self._root / prefix).resolve()
        try:
            path.relative_to(self._root)
        except ValueError as e:
            raise InvalidStorageKey("prefix escapes storage root") from e
        if not path.exists():
            return report
        try:
            report.deleted = sum(1 for item in path.rglob("*") if item.is_file())
            shutil.rmtree(path)
        except OSError as e:
            report.add_failure(prefix, f"{type(e).__name__}: {e}")
            safe_log(
                f"[Storage][delete] backend=local op=prefix prefix={_mask_key(prefix)} "
                f"failed={type(e).__name__}"
            )
        return report


class S3Backend:
    """S3 兼容对象存储；客户端可注入（离线测试用假对象，不触网）。"""

    backend = BACKEND_S3

    def __init__(self, client=None):
        self._client = client

    @property
    def client(self):
        if self._client is None:
            self._client = get_s3_storage()
        return self._client

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        validate_key(key)
        self.client.upload_file(file_content=data, file_name=key, content_type=content_type)
        safe_log(f"[S3Storage] put key={_mask_key(key)} bytes={len(data)}")
        return key

    def get(self, key: str) -> Optional[bytes]:
        try:
            validate_key(key)
            return self.client.read_file(file_key=key)
        except Exception as e:
            safe_log(f"[S3Storage] get failed key={_mask_key(key)} error={type(e).__name__}")
            return None

    def exists(self, key: str) -> Optional[bool]:
        """S3 无经过真实 bucket 验证的 head/list 能力，一律报“未知”。"""
        try:
            validate_key(key)
        except InvalidStorageKey:
            return False
        return None

    def url(self, key: str, expire: int = 3600) -> Optional[str]:
        try:
            url = self.client.generate_presigned_url(key=key, expire_time=expire)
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
                result = self.client.delete_file(file_key=key)
                if _delete_result_absent(result):
                    report.absent += 1
                    safe_log(f"[S3Storage] delete absent key={_mask_key(key)}")
                else:
                    report.deleted += 1
            except InvalidStorageKey as e:
                report.add_failure(key, f"invalid_key: {e}")
            except Exception as e:
                # 对象本就不存在时删除视为成功（幂等），但不算“删掉了”
                if _is_missing_error(e):
                    report.absent += 1
                    safe_log(f"[S3Storage] delete missing key={_mask_key(key)}")
                    continue
                report.add_failure(key, f"{type(e).__name__}: {e}")
                safe_log(f"[S3Storage] delete failed key={_mask_key(key)} error={type(e).__name__}")
        return report

    def delete_prefix(self, prefix: str) -> DeleteReport:
        """旧路径按前缀删除：能列举就列举；SDK 无 list 能力时退化为固定文件名。

        与 boto3 后端（`S3_ENDPOINT_URL`，见 s3_boto_backend.py）的差异：那边用
        ListObjectsV2 分页列出全部对象再删；这条旧路径没有经过验证的 list 能力，
        只能按固定文件名退化，**无法**清掉未知对象（例如将来新增的产物名），
        PR 描述与日志都不得宣称“彻底清理”。
        """
        validate_prefix(prefix)
        keys = self._list_prefix(prefix)
        if keys is None:
            keys = [f"{prefix}/{name}" for name in KNOWN_OUTPUT_FILES]
            safe_log(
                f"[Storage][delete] backend=s3 op=prefix prefix={_mask_key(prefix)} "
                f"list_unsupported=1 limited=1"
            )
        return self.delete(keys)

    def _list_prefix(self, prefix: str) -> Optional[List[str]]:
        """尝试列举前缀下的对象；无 list 能力或调用失败时返回 None。"""
        for attr in ("list_files", "list_objects", "list_objects_v2"):
            lister = getattr(self.client, attr, None)
            if not callable(lister):
                continue
            try:
                payload = lister(prefix=prefix) if attr != "list_objects_v2" else lister(Prefix=prefix)
            except Exception as e:
                safe_log(
                    f"[Storage][delete] backend=s3 op=list prefix={_mask_key(prefix)} "
                    f"error={type(e).__name__}"
                )
                return None
            return _normalize_listing(payload, prefix)
        return None


def _normalize_listing(payload, prefix: str) -> Optional[List[str]]:
    """把 SDK 列举结果归一化为 key 列表；结构未知时返回 None（退化为固定文件名）。"""
    if isinstance(payload, dict):
        payload = payload.get("Contents") or payload.get("files") or []
    if not isinstance(payload, (list, tuple)):
        return None
    keys: List[str] = []
    for item in payload:
        if isinstance(item, str):
            key = item
        elif isinstance(item, dict):
            key = item.get("key") or item.get("Key") or item.get("name")
        else:
            key = getattr(item, "key", None)
        if isinstance(key, str) and key.startswith(prefix.rstrip("/") + "/"):
            keys.append(key)
    return keys


# ============================================================================
# 历史公开函数（薄包装，下一阶段删除）
# ============================================================================


def upload_job_outputs(user_id: str, job_id: str, output_dir: Path) -> dict:
    """上传产物（ZIP / metadata / index）到当前后端，返回 key 映射。

    index.md 与另外两个产物同走一套 key 布局：它不单独入库，但会被对象前缀
    删除一并清理（见 docs/storage-consistency.md §5.2）。
    """
    if not is_safe_segment(user_id) or not is_safe_segment(job_id):
        safe_log("[Storage] invalid_key_segment op=upload job_outputs")
        raise InvalidStorageKey("unsafe user_id/job_id segment")

    port = get_storage()
    output_dir = Path(output_dir)
    artifacts = (
        ("zip_key", "skills_output.zip", "output.zip", "application/zip"),
        ("metadata_key", "metadata.json", "metadata.json", "application/json"),
        ("index_key", "index.md", "index.md", "text/markdown"),
    )
    keys = {}
    for field_name, source_name, dest_name, content_type in artifacts:
        source = output_dir / source_name
        if not source.is_file():
            continue
        key = f"skills/{user_id}/{job_id}/{dest_name}"
        keys[field_name] = port.put(key, source.read_bytes(), content_type)
        safe_log(f"[Storage] upload_job_outputs backend={port.backend} key={_mask_key(key)}")

    safe_log(f"[Storage] Job {job_id}: uploaded {len(keys)} files (backend={port.backend})")
    return keys


def upload_original_file(user_id: str, job_id: str, file_path: Path) -> Optional[str]:
    """上传原始 PDF，返回对象 key；文件不存在或 key 段不合规时返回 None。"""
    file_path = Path(file_path)
    if not file_path.exists():
        safe_log(f"[Storage] Original file not found: {file_path}")
        return None
    if not is_safe_segment(user_id) or not is_safe_segment(job_id):
        safe_log("[Storage] invalid_key_segment op=upload_original")
        return None

    ext = file_path.suffix.lower()
    content_types = {".pdf": "application/pdf", ".epub": "application/epub+zip"}
    content_type = content_types.get(ext, "application/octet-stream")

    key = f"uploads/{user_id}/{job_id}/{file_path.name}"
    try:
        port = get_storage()
        port.put(key, file_path.read_bytes(), content_type)
    except InvalidStorageKey as e:
        safe_log(f"[Storage] invalid_key op=upload_original error={e}")
        return None
    safe_log(f"[Storage] upload_original backend={port.backend} key={_mask_key(key)}")
    return key


def generate_download_url(s3_key: str, expire_time: int = 86400) -> Optional[str]:
    """生成下载地址（本地模式走 /api/local-download，S3 模式走预签名）。"""
    return get_storage().url(s3_key, expire=expire_time)


def storage_object_exists(key: str) -> Optional[bool]:
    """对象存在性探测（三态：True / False / None，None 表示能力未知）。"""
    return get_storage().exists(key)


def delete_job_files(s3_keys: list) -> int:
    """按 key 删除，返回成功条数（兼容旧签名的 int 语义）。"""
    return get_storage().delete(s3_keys).deleted


def delete_job_prefix(prefix: str) -> DeleteReport:
    """按前缀删除，返回 DeleteReport（新调用点用这个，拿得到失败清单）。"""
    return get_storage().delete_prefix(prefix)


def read_metadata_from_s3(s3_key: str) -> Optional[dict]:
    """读取 metadata.json；失败返回 None。"""
    return read_json(get_storage(), s3_key)
