"""存储端口（阶段 4 切片 3，见 docs/storage-consistency.md §2）。

把 S3 与本地两套实现收敛到同一接口，业务层只依赖 `StoragePort`，
不再自己判断 `USE_LOCAL_STORAGE`。key 规则、前缀规则与打码集中在这里：

- key 完整形态：`<skills|uploads>/<segment>/<segment>/<file>`；
- `delete_prefix` 只接受三段前缀，内部追加 `/`，永不触碰存储根目录；
- `exists()` 的三态语义保持现状：True / False / None，其中 None 表示
  “后端不支持探测或探测失败”，调用方**不得**当成 missing。

本模块只做契约与校验，不碰 `/tmp`、不写 DB、不做归属鉴权
（那三件事分别属于 app 层与数据库层）。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Protocol, Sequence, Tuple, runtime_checkable

BACKEND_S3 = "s3"
BACKEND_LOCAL = "local"

# key 的一级前缀：只允许这两类对象，其它布局一律拒绝
LAYOUT_PREFIXES = ("skills", "uploads")

_SEGMENT_RE = re.compile(r"[A-Za-z0-9._+@-]{1,128}")


class InvalidStorageKey(ValueError):
    """key/prefix 不符合布局或段白名单；调用方必须 fail closed（拒绝而非猜测）。"""


def mask_segment(value) -> str:
    """日志脱敏：user_id 形如 `user_+8613800138000_ab12cd34`，只保留首尾各 4 个字符。"""
    text = str(value) if value else ""
    if not text:
        return "-"
    if len(text) <= 8:
        return "****"
    return f"{text[:4]}****{text[-4:]}"


def mask_key(key) -> str:
    """存储 key/prefix 脱敏：保留 `skills|uploads/{user}/{job}/file` 布局，只打码 user 段。"""
    parts = str(key or "").split("/")
    if len(parts) >= 3 and parts[1]:
        parts[1] = mask_segment(parts[1])
    return "/".join(parts)


def use_local_storage() -> bool:
    """是否使用本地对象存储（唯一的环境变量判断点）。"""
    return os.getenv("USE_LOCAL_STORAGE", "false").lower() == "true"


def local_storage_root(create: bool = True) -> Path:
    """本地对象存储根目录；`LOCAL_DATA_DIR` 未设置时退回 `data/`。

    `create=False` 供只读扫描（GC 脚本）使用，避免扫描动作顺手造目录。
    """
    root = Path(os.getenv("LOCAL_DATA_DIR") or "data") / "storage"
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def is_safe_segment(value) -> bool:
    """key 段校验：只允许 `[A-Za-z0-9._+@-]{1,128}`，且不得是 `.` / `..`。

    user_id / job_id 会被拼进对象 key 与本地目录名：分隔符、`..`、内部空白、
    超长都会造成段数错位或路径逃逸，因此按白名单收紧（修 S15）。
    """
    if not isinstance(value, str):
        return False
    if not _SEGMENT_RE.fullmatch(value):
        return False
    return value not in (".", "..")


def validate_key(key) -> str:
    """校验完整 key，返回原 key；不合规抛 `InvalidStorageKey`。

    `..`、`.`、空段、绝对路径、反斜杠、NUL、段数不符都在这里拦住。
    """
    if not isinstance(key, str) or not key:
        raise InvalidStorageKey("empty key")
    if "\\" in key or "\x00" in key or key.startswith("/"):
        raise InvalidStorageKey("invalid character or absolute path")
    parts = key.split("/")
    if len(parts) != 4:
        raise InvalidStorageKey("expect <skills|uploads>/<user>/<job>/<file>")
    if parts[0] not in LAYOUT_PREFIXES:
        raise InvalidStorageKey("unknown layout prefix")
    if not is_safe_segment(parts[1]) or not is_safe_segment(parts[2]):
        raise InvalidStorageKey("invalid key segment")
    filename = parts[3]
    if not filename or filename in (".", ".."):
        raise InvalidStorageKey("invalid file name")
    return key


def validate_prefix(prefix) -> str:
    """校验三段前缀（`skills/{user}/{job}` / `uploads/{user}/{job}`），返回原值。

    只接受三段、不带尾部 `/` 的写法：这既是删除的安全边界，也避免
    `""`、`"skills"`、`"skills/{user}"` 这类宽前缀误删整片数据。
    """
    if not isinstance(prefix, str) or not prefix:
        raise InvalidStorageKey("empty prefix")
    if "\\" in prefix or "\x00" in prefix or prefix.startswith("/"):
        raise InvalidStorageKey("invalid character or absolute path")
    parts = prefix.split("/")
    if len(parts) != 3:
        raise InvalidStorageKey("expect <skills|uploads>/<user>/<job>")
    if parts[0] not in LAYOUT_PREFIXES:
        raise InvalidStorageKey("unknown layout prefix")
    if not is_safe_segment(parts[1]) or not is_safe_segment(parts[2]):
        raise InvalidStorageKey("invalid prefix segment")
    return prefix


def job_prefixes(owner_id, job_id) -> Tuple[str, str]:
    """按布局返回 `(skills 前缀, uploads 前缀)`；段不合规时抛 `InvalidStorageKey`。

    删除/回滚只在前缀可解析时才删前缀，调用方捕获异常后退化为按 key 删除，
    记 `prefix_unresolved`，不猜 owner。
    """
    if not is_safe_segment(owner_id) or not is_safe_segment(job_id):
        raise InvalidStorageKey("unsafe owner/job segment")
    return (
        validate_prefix(f"skills/{owner_id}/{job_id}"),
        validate_prefix(f"uploads/{owner_id}/{job_id}"),
    )


@dataclass
class DeleteReport:
    """一次删除操作的结果。

    `deleted` 只计「确实删掉」的对象；`absent` 计后端确认本就不存在的对象
    （S3 DeleteObject 幂等，不能都算成删除成功，否则统计虚高）；
    `failed` 里是 `(key 或 prefix, 错误摘要)`。
    """

    backend: str
    deleted: int = 0
    absent: int = 0
    failed: List[Tuple[str, str]] = field(default_factory=list)

    def add_failure(self, target, error: str) -> None:
        self.failed.append((str(target), str(error)))

    def merge(self, other: "DeleteReport") -> "DeleteReport":
        self.deleted += other.deleted
        self.absent += other.absent
        self.failed.extend(other.failed)
        return self


@runtime_checkable
class StoragePort(Protocol):
    """对象存储端口；两个实现见 `storage/s3_storage.py` 的 S3Backend / LocalBackend。"""

    backend: str

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str: ...

    def get(self, key: str) -> Optional[bytes]: ...

    def exists(self, key: str) -> Optional[bool]: ...

    def url(self, key: str, expire: int = 3600) -> Optional[str]: ...

    def delete(self, keys: Sequence[str]) -> DeleteReport: ...

    def delete_prefix(self, prefix: str) -> DeleteReport: ...


def read_json(port: StoragePort, key: str) -> Optional[dict]:
    """读取并解析 JSON 对象；读不到/解析失败/不是对象时返回 None 并记日志。"""
    try:
        data = port.get(key)
    except InvalidStorageKey:
        _log(f"[Storage] read_json invalid_key key={mask_key(key)}")
        return None
    except Exception as e:  # 网络/SDK 异常一律降级为 None，不向上冒泡
        _log(f"[Storage] read_json failed key={mask_key(key)} error={type(e).__name__}")
        return None
    if not data:
        return None
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        _log(f"[Storage] read_json decode_failed key={mask_key(key)} error={type(e).__name__}")
        return None
    if not isinstance(payload, dict):
        _log(f"[Storage] read_json not_an_object key={mask_key(key)}")
        return None
    return payload


def get_storage() -> StoragePort:
    """唯一工厂：按 `USE_LOCAL_STORAGE` 与 `S3_ENDPOINT_URL` 选择后端。

    `USE_LOCAL_STORAGE=true` 走本地；否则配置了 `S3_ENDPOINT_URL` 走 boto3 版
    标准 S3 兼容后端，未配置维持原 `S3Backend`（清掉该环境变量即回滚）。
    延迟 import 避免循环依赖；业务代码不得再自行判断环境变量。
    """
    from storage.s3_storage import LocalBackend, S3Backend

    if use_local_storage():
        return LocalBackend()
    if (os.getenv("S3_ENDPOINT_URL") or "").strip():
        from storage.s3_boto_backend import BotoS3Backend

        return BotoS3Backend()
    return S3Backend()


def _log(msg: str) -> None:
    """本模块日志：走 storage 层已有的 safe_log，保证与应用日志同一出口。"""
    try:
        from storage.s3_storage import safe_log

        safe_log(msg)
    except Exception:
        try:
            print(msg, flush=True)
        except Exception:
            pass
