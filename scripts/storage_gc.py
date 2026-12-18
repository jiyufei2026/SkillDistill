#!/usr/bin/env python3
"""本地对象存储孤儿清理（阶段 4 切片 3，见 docs/storage-consistency.md §5.4）。

默认 **dry-run**：只打印将被删除的 key / 前缀，不动任何文件；`--apply` 才真删。

候选判定：本地对象存储里符合 `<skills|uploads>/<owner>/<job>` 布局的目录，
其 `job_id` 既不在 `user_skills`，也不在当前进程的 job_store 中，且目录
mtime 早于 `--min-age-hours`（默认 24 小时）。

安全约束：
- **fail closed**：DB 查询抛错、或一次查询就拉满 `DB_ROW_LIMIT`（可能被截断）
  时直接退出，不做任何删除；`DB_ROW_LIMIT` 对应 Supabase 项目的 Max Rows 设置，
  调整服务端上限后必须同步本常量，否则护栏会误判；
- 不匹配布局的路径一律跳过并记 `unexpected_layout`；
- 只支持本地后端；S3 全量 GC 需要先确认 SDK 的 list/head 能力，本切片不做；
- 不 import app.py：避免拉起 Flask 应用、启动期 DB/磁盘恢复等副作用，
  配置全部从环境变量读（USE_LOCAL_STORAGE / USE_LOCAL_DB / LOCAL_DATA_DIR）。

用法：
    USE_LOCAL_STORAGE=true LOCAL_DATA_DIR=/var/lib/skilldistill \
        python3 scripts/storage_gc.py --dry-run
    ... python3 scripts/storage_gc.py --apply --limit 50
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from storage.port import (  # noqa: E402  （必须先补 sys.path）
    InvalidStorageKey,
    LAYOUT_PREFIXES,
    get_storage,
    local_storage_root,
    mask_key,
    mask_segment,
    use_local_storage,
    validate_prefix,
)

FAILURES_FILE = "storage_gc_failures.jsonl"
DEFAULT_MIN_AGE_HOURS = 24.0
# Supabase/PostgREST 单次响应默认上限；拿满就无法判断是否还有下一页，
# 少掉的活跃 job 会被误判成孤儿，因此宁可不删（fail closed）。
DB_ROW_LIMIT = 1000

EXIT_OK = 0
EXIT_FAILURES = 1
EXIT_UNSUPPORTED_BACKEND = 2
EXIT_DB_UNAVAILABLE = 3


def _db_job_ids() -> Set[str]:
    """`user_skills` 里的全部 job_id；查询失败时抛异常，由 main 兜住并 fail closed。"""
    from storage.database.supabase_client import get_supabase_client

    client = get_supabase_client(use_service_role=True)
    response = client.table("user_skills").select("job_id").execute()
    rows = getattr(response, "data", None) or []
    # 护栏：一次拉满就说明结果可能被截断（分页留后续），多出来的活跃 job 不在
    # active_ids 里，会被当成「孤儿 + 超龄」删掉，这里必须直接放弃本轮。
    if len(rows) >= DB_ROW_LIMIT:
        raise RuntimeError("db_rows_truncated")
    return {
        row.get("job_id")
        for row in rows
        if isinstance(row, dict) and row.get("job_id")
    }


def _process_job_ids() -> Set[str]:
    """当前进程 job_store 里的 job_id。

    独立脚本启动时恒为空；若在已导入 app 的进程内调用（测试/运维 REPL），
    则尊重内存中的活跃任务，避免误删正在收尾的任务对象。
    """
    app_module = sys.modules.get("app")
    if app_module is None:
        return set()
    try:
        return set(app_module.job_store.list_jobs().keys())
    except Exception:
        return set()


def _candidate_age_hours(path: Path) -> float:
    return max(0.0, (time.time() - path.stat().st_mtime) / 3600.0)


def _scan(root: Path, active_ids: Set[str], min_age_hours: float,
          limit: int) -> Tuple[List[Tuple[str, str, float]], int]:
    """扫描候选前缀；返回 (候选列表, 布局不符跳过数)。

    候选元素为 `(prefix, job_id, age_hours)`，按前缀排序保证输出确定。
    """
    candidates: List[Tuple[str, str, float]] = []
    unexpected = 0

    for layout in LAYOUT_PREFIXES:
        base = root / layout
        if not base.is_dir():
            continue
        try:
            owner_dirs = sorted(base.iterdir())
        except OSError as e:
            print(f"[GC] scan_failed layout={layout} error={type(e).__name__}")
            continue
        for owner_dir in owner_dirs:
            if not owner_dir.is_dir():
                unexpected += 1
                print(f"[GC] skip unexpected_layout path={mask_key(str(owner_dir.relative_to(root)))}")
                continue
            try:
                job_dirs = sorted(owner_dir.iterdir())
            except OSError as e:
                print(f"[GC] scan_failed layout={layout} error={type(e).__name__}")
                continue
            for job_dir in job_dirs:
                if not job_dir.is_dir():
                    unexpected += 1
                    print(
                        f"[GC] skip unexpected_layout "
                        f"path={mask_key(str(job_dir.relative_to(root)))}"
                    )
                    continue
                job_id = job_dir.name
                try:
                    prefix = validate_prefix(f"{layout}/{owner_dir.name}/{job_id}")
                except InvalidStorageKey:
                    unexpected += 1
                    print(
                        f"[GC] skip unexpected_layout "
                        f"path={mask_key(str(job_dir.relative_to(root)))}"
                    )
                    continue
                if job_id in active_ids:
                    continue
                try:
                    age_hours = _candidate_age_hours(job_dir)
                except OSError:
                    continue
                if age_hours < min_age_hours:
                    continue
                candidates.append((prefix, job_id, age_hours))
                if limit and len(candidates) >= limit:
                    return candidates, unexpected

    return candidates, unexpected


def _record_failure(target: str, job_id: str, error: str, backend: str) -> None:
    """失败清单追加一行；写不进去只打印，不影响退出码判断。

    错误串可能带完整绝对路径或 `s3://bucket/...`（含 user_id），入库前按
    前缀里的 owner 做子串替换；不能用 `mask_key`，它只认 `split('/')[1]`。
    """
    parts = str(target or "").split("/")
    owner = parts[1] if len(parts) >= 3 and parts[0] in LAYOUT_PREFIXES else ""
    error_text = str(error or "")
    if owner and owner in error_text:
        error_text = error_text.replace(owner, mask_segment(owner))
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "backend": backend,
        "op": "prefix",
        "target": mask_key(target),
        "job_id": job_id,
        "error": error_text[:300],
    }
    path = local_storage_root(create=False).parent / FAILURES_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"[GC] failure_list_unwritable error={type(e).__name__}")


def _parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="本地对象存储孤儿清理：默认 dry-run，--apply 才真删"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只打印候选（默认）")
    mode.add_argument("--apply", action="store_true", help="真正删除候选前缀")
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="最多处理多少个候选（0 表示不限制，负数非法）",
    )
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=DEFAULT_MIN_AGE_HOURS,
        help=(
            f"目录 mtime 至少多久才算孤儿（默认 {DEFAULT_MIN_AGE_HOURS:g} 小时）。"
            "注意：独立运行看不到内存中的在途任务，0 会把"
            "「原件已上传、DB 行未写」的任务对象也算成孤儿"
        ),
    )
    args = parser.parse_args(argv)
    if args.limit < 0:
        # 负数不能被 max(0, …) 静默变成“不限”，否则与 help 相反
        parser.error("--limit 不能为负数")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    apply = bool(args.apply)

    if not use_local_storage():
        print(
            "[GC] backend=s3 not_supported abort "
            "(S3 全量 GC 需先验证 SDK list/head 能力)"
        )
        return EXIT_UNSUPPORTED_BACKEND

    root = local_storage_root(create=False)
    if not root.is_dir():
        print(f"[GC] storage_root_missing path={root}")
        return EXIT_OK

    try:
        active_ids = _db_job_ids() | _process_job_ids()
    except Exception as e:
        # fail closed：DB 不可用时不猜哪些对象是孤儿
        print(f"[GC] db_unavailable abort error={type(e).__name__}")
        return EXIT_DB_UNAVAILABLE

    candidates, unexpected = _scan(
        root, active_ids, max(0.0, args.min_age_hours), args.limit
    )

    for prefix, job_id, age_hours in candidates:
        print(f"[GC] candidate prefix={mask_key(prefix)} job={job_id} age_h={age_hours:.1f}")

    if not apply:
        print(f"[GC] dry-run candidates={len(candidates)} skipped={unexpected}")
        return EXIT_OK

    deleted = 0
    failures = 0
    storage = get_storage()
    for prefix, job_id, _age in candidates:
        try:
            report = storage.delete_prefix(prefix)
        except Exception as e:
            failures += 1
            _record_failure(prefix, job_id, f"{type(e).__name__}: {e}", storage.backend)
            print(f"[GC] failed prefix={mask_key(prefix)} job={job_id} error={type(e).__name__}")
            continue
        deleted += report.deleted
        for target, error in report.failed:
            failures += 1
            _record_failure(target or prefix, job_id, error, storage.backend)
            print(f"[GC] failed prefix={mask_key(target or prefix)} job={job_id}")

    print(
        f"[GC] apply candidates={len(candidates)} deleted={deleted} "
        f"failed={failures} skipped={unexpected}"
    )
    return EXIT_OK if failures == 0 else EXIT_FAILURES


if __name__ == "__main__":
    sys.exit(main())
