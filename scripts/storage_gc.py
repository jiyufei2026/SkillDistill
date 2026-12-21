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

重试模式（`--retry-failures`）：消费 `LOCAL_DATA_DIR/storage_gc_failures.jsonl`
（与 app.py `_storage_failures_path` 同一路径），逐条重试残留对象：成功即移除，
失败保留并把 `retry_count` 加一；默认只打印，`--apply` 才真删。

清单里的 `target` 是**打码后**路径（user 段变成 `abcd****wxyz`），不能直接删：
按 `job_id` + 布局段找回本地真实 owner，要求 `mask_segment(owner)` 与清单里的段
一致才删，不在清单里还原完整 user_id。目标确定已不存在才视为「已清理」并移除，
因此可重复运行；目录 stat/列举失败（权限、IO）属于「无法判断」，记
`[GC] resolve_unavailable`、计失败并保留条目，不能当成已清理。坏行（JSON 解析
失败、缺 `job_id`）跳过不动、原样保留。该模式不查 DB、不受 `--min-age-hours`
影响，但依赖本地目录布局，故只支持本地后端。清单是「读-改-写」，别在应用高频
删除时并发运行，否则期间新追加的行可能被覆盖。

用法：
    USE_LOCAL_STORAGE=true LOCAL_DATA_DIR=/var/lib/skilldistill \
        python3 scripts/storage_gc.py --dry-run
    ... python3 scripts/storage_gc.py --apply --limit 50
    ... python3 scripts/storage_gc.py --retry-failures [--apply]
"""

import argparse
import json
import os
import stat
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
    is_safe_segment,
    local_storage_root,
    mask_key,
    mask_segment,
    use_local_storage,
    validate_key,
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
EXIT_LAYOUT_MISSING = 4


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


# ============================================================================
# 失败清单重试（阶段 4 收尾）：条目 → 真实可删目标 → 重试 → 回写清单
# ============================================================================


def _read_failures(path: Path) -> Tuple[List[dict], List[str]]:
    """读清单，返回 (可处理条目, 坏行原文)。

    坏行（JSON 解析失败、不是对象、`job_id` 缺失或不安全）不参与重试，但按原文
    回写，人工排查时仍能看到原始内容。
    """
    entries: List[dict] = []
    bad: List[str] = []
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return entries, bad
    except OSError as e:
        print(f"[GC] failures_file_unreadable error={type(e).__name__}")
        return entries, bad

    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            bad.append(line)
            continue
        if not isinstance(payload, dict) or not is_safe_segment(payload.get("job_id")):
            bad.append(line)
            continue
        entries.append(payload)
    return entries, bad


def _path_kind(path: Path) -> str:
    """路径三态：`dir` / `absent`（确定不存在）/ `unknown`（stat 失败，无法判断）。

    不能用 `Path.is_dir()`：它把 `OSError` 吞成 `False`，权限不足的目录会被
    判成「不存在」，条目随后被当成已清理移除，对象就成了无痕孤儿。
    """
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unknown"
    return "dir" if stat.S_ISDIR(mode) else "absent"


def _job_owner_dirs(
    root: Path, layout: str, job_id: str, masked_owner: Optional[str] = None
) -> Tuple[List[Path], bool]:
    """`<root>/<layout>/*/<job_id>` 的 owner 目录；返回 (命中列表, 是否无法判断)。

    `masked_owner` 给定时只保留打码段一致的 owner（非 3/4 段 target 的兜底不传，
    见 `_resolve_targets`）。列举或 stat 失败一律报「无法判断」，由调用方计失败并
    保留条目，不能退化成「已清理」。
    """
    base = root / layout
    kind = _path_kind(base)
    if kind == "absent":
        return [], False
    if kind == "unknown":
        return [], True
    try:
        owner_dirs = sorted(base.iterdir())
    except OSError:
        return [], True

    found: List[Path] = []
    unknown = False
    for owner_dir in owner_dirs:
        if masked_owner is not None and mask_segment(owner_dir.name) != masked_owner:
            continue
        kind = _path_kind(owner_dir / job_id)
        if kind == "unknown":
            unknown = True
        elif kind == "dir":
            found.append(owner_dir)
    return found, unknown


def _resolve_targets(root: Path, entry: dict) -> Tuple[List[Tuple[str, str]], bool]:
    """把一条清单记录还原成 `((op, target) 列表, 是否无法判断)`。

    `target` 的 user 段是打码值，只能做反查校验：按 `job_id` 找到本地真实 owner
    后，要求 `mask_segment(owner)` 与清单里的段一致才删，避免撞车时删到别人的
    对象。空列表 + `False` 表示确定目标已不存在；`True` 表示有目录读不了、
    不能判断，调用方必须计失败并保留条目。
    """
    target = str(entry.get("target") or "")
    job_id = str(entry.get("job_id"))
    parts = target.split("/")
    unresolved = False

    if len(parts) in (3, 4) and parts[0] in LAYOUT_PREFIXES:
        layout, masked_owner = parts[0], parts[1]
        if _path_kind(root / layout) == "absent":
            # 仅 `--allow-missing-layout` 能走到这里：告警后沿用旧语义
            # 按「确定不存在」摘除条目；默认已在体检阶段整轮拦停。
            print(f"[GC] layout_missing layout={layout} job={job_id}")
        dirs, unknown = _job_owner_dirs(root, layout, job_id, masked_owner)
        prefixes = [f"{layout}/{d.name}/{job_id}" for d in dirs]
        if len(parts) == 4:
            return [("delete", f"{prefix}/{parts[3]}") for prefix in prefixes], unknown
        return [("prefix", prefix) for prefix in prefixes], unknown

    # target 不可解析（批量按键删除失败记的是 `keys=N`，没有 key 名）：退回
    # 「两布局 × 所有同 job_id 的 owner 目录」删前缀，这条路不做打码比对。
    targets: List[Tuple[str, str]] = []
    for layout in LAYOUT_PREFIXES:
        dirs, unknown = _job_owner_dirs(root, layout, job_id)
        unresolved = unresolved or unknown
        targets.extend(("prefix", f"{layout}/{d.name}/{job_id}") for d in dirs)
    return targets, unresolved


def _entry_layouts(entry: dict) -> List[str]:
    """清单条目引用的布局键：3/4 段布局 target 取首段；兜底路径算两个布局。"""
    parts = str(entry.get("target") or "").split("/")
    if len(parts) in (3, 4) and parts[0] in LAYOUT_PREFIXES:
        return [parts[0]]
    return list(LAYOUT_PREFIXES)


def _missing_layouts(root: Path, entries: List[dict]) -> List[Tuple[str, str]]:
    """布局体检：返回 `[(layout, 触发条目 job_id)]`，只认 `_path_kind` 的 `absent`。

    `unknown`（stat 失败，如自指软链/权限错误）不是「缺失」，不在这里拦停，
    交给 `_job_owner_dirs` 走 `resolve_unavailable`。
    """
    missing: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    for entry in entries:
        job_id = str(entry.get("job_id"))
        for layout in _entry_layouts(entry):
            if layout in seen:
                continue
            if _path_kind(root / layout) == "absent":
                seen.add(layout)
                missing.append((layout, job_id))
    return missing


def _retry_entry(storage, root: Path, entry: dict) -> List[Tuple[str, str]]:
    """重试一条清单记录；返回仍失败的目标列表，空列表即清理成功。"""
    targets, unresolved = _resolve_targets(root, entry)
    failures: List[Tuple[str, str]] = []
    if unresolved:
        # 目录不可读 ≠ 已清理：条目保留，交给下次重试或人工排查
        print(
            f"[GC] resolve_unavailable job={entry.get('job_id')} "
            f"target={entry.get('target')}"
        )
        failures.append((str(entry.get("target") or entry.get("job_id")), "resolve_unavailable"))

    for op, target in targets:
        try:
            if op == "delete":
                report = storage.delete([validate_key(target)])
            else:
                report = storage.delete_prefix(validate_prefix(target))
        except InvalidStorageKey:
            failures.append((target, "invalid_target"))
            continue
        except Exception as e:
            failures.append((target, f"{type(e).__name__}: {e}"))
            continue
        for failed_target, error in getattr(report, "failed", None) or []:
            failures.append((failed_target or target, error))
    return failures


def _write_failures(path: Path, entries: List[dict], bad: List[str]) -> None:
    """回写清单：`entries` 里只剩仍失败的行，坏行原样跟着走，空清单删文件。"""
    lines = [json.dumps(entry, ensure_ascii=False) for entry in entries] + list(bad)
    tmp = path.with_name(f"{path.name}.tmp")
    try:
        if not lines:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        print(f"[GC] failures_file_unwritable error={type(e).__name__}")


def _retry_count(entry: dict) -> int:
    """读 `retry_count`：清单被写坏成非数字时按 0 处理并记日志，不中断整轮。"""
    raw = entry.get("retry_count")
    if raw is None:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        print(f"[GC] retry_count_invalid job={entry.get('job_id')} value={str(raw)[:32]!r}")
        return 0


def _retry_failures(apply: bool, root: Path, allow_missing_layout: bool = False) -> int:
    """重试失败清单：成功即移除，失败保留并累加 `retry_count`。"""
    # 与 app.py `_storage_failures_path` 同一路径
    path = local_storage_root(create=False).parent / FAILURES_FILE
    entries, bad = _read_failures(path)
    print(f"[GC] failures_file={path} entries={len(entries)} bad={len(bad)}")

    if not apply:
        for entry in entries:
            print(f"[GC] retry_candidate job={entry.get('job_id')} target={entry.get('target')}")
        print(f"[GC] dry-run retry_candidates={len(entries)} skipped_bad={len(bad)}")
        return EXIT_OK

    if not allow_missing_layout:
        # 真删前做布局体检：任一引用布局确定缺失就整轮拦停，不删对象、不动清单
        missing = _missing_layouts(root, entries)
        if missing:
            for layout, job_id in missing:
                print(f"[GC] layout_missing layout={layout} job={job_id}")
            print(
                f"[GC] layout_missing_abort layouts={','.join(l for l, _ in missing)} "
                "hint=--allow-missing-layout"
            )
            return EXIT_LAYOUT_MISSING

    storage = get_storage()
    remaining: List[dict] = []
    cleaned = 0
    failed = 0
    for entry in entries:
        errors = _retry_entry(storage, root, entry)
        if not errors:
            cleaned += 1
            print(f"[GC] retry_ok job={entry.get('job_id')} target={entry.get('target')}")
            continue

        failed += 1
        entry["retry_count"] = _retry_count(entry) + 1
        entry["last_retry_at"] = datetime.now().isoformat(timespec="seconds")
        remaining.append(entry)
        target_text, error_text = errors[0]
        owner = str(target_text).split("/")[1] if str(target_text).count("/") >= 2 else ""
        # 错误串常带完整绝对路径，日志出口一样按 owner 打码，不泄露 user_id
        if owner:
            error_text = str(error_text).replace(owner, mask_segment(owner))
        print(
            f"[GC] retry_failed job={entry.get('job_id')} target={mask_key(target_text)} "
            f"retry_count={entry['retry_count']} error={str(error_text)[:120]}"
        )

    if cleaned or failed:
        _write_failures(path, remaining, bad)

    print(
        f"[GC] retry entries={len(entries)} cleaned={cleaned} kept={len(remaining)} "
        f"failed={failed} skipped_bad={len(bad)}"
    )
    return EXIT_OK if failed == 0 else EXIT_FAILURES


def _parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="本地对象存储孤儿清理与失败清单重试：默认 dry-run，--apply 才真删"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只打印候选（默认）")
    mode.add_argument("--apply", action="store_true", help="真正删除候选前缀")
    parser.add_argument(
        "--retry-failures", action="store_true",
        help="消费 storage_gc_failures.jsonl 并重试（仍需 --apply 才真删）",
    )
    parser.add_argument(
        "--allow-missing-layout", action="store_true",
        help="布局目录缺失时仅告警并继续（旧语义，默认整轮拦停退出 4）",
    )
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
    if args.retry_failures:
        if not root.is_dir():
            # 目标还原全靠本地目录：根目录缺失时「还在」会被误判成「已清空」，
            # 因此直接跳过、不动清单。
            print(f"[GC] storage_root_missing path={root} retry_skipped")
            return EXIT_OK
        return _retry_failures(apply, root, args.allow_missing_layout)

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
