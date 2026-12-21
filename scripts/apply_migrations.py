#!/usr/bin/env python3
"""按文件名顺序执行 migrations/*.sql，单事务提交，失败整体回滚。

用法：DATABASE_URL=postgresql://... python3 scripts/apply_migrations.py
导入本模块不会连接数据库，psycopg 仅在真正执行时懒加载。
"""

import os
import sys
from contextlib import suppress
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


def load_migrations(migrations_dir=None):
    """返回按文件名升序排列的 SQL 文件列表。"""
    directory = Path(migrations_dir) if migrations_dir else MIGRATIONS_DIR
    return sorted(directory.glob("*.sql"), key=lambda path: path.name)


def apply_migrations(database_url, migrations_dir=None, connect=None):
    """在单个事务内依次执行全部迁移，返回已应用的文件名列表。"""
    if not database_url:
        raise ValueError("DATABASE_URL is required")
    files = load_migrations(migrations_dir)
    if connect is None:
        import psycopg

        connect = psycopg.connect

    applied = []
    conn = connect(database_url)
    try:
        cursor = conn.cursor()
        try:
            for path in files:
                cursor.execute(path.read_text(encoding="utf-8"))
                applied.append(path.name)
        finally:
            with suppress(Exception):
                cursor.close()
        conn.commit()
    except Exception:
        with suppress(Exception):
            conn.rollback()
        raise
    finally:
        with suppress(Exception):
            conn.close()
    return applied


def main():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    try:
        applied = apply_migrations(database_url)
    except Exception as exc:
        print(
            f"Migration failed, transaction rolled back: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    if not applied:
        print("No migration files found")
        return 0
    for name in applied:
        print(f"applied {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
