"""PostgreSQL adapter (psycopg v3) for the Supabase subset used by app.py.

One lazy connection per client (short-lived per operation; single-process assumption).
psycopg is imported lazily so offline envs keep working while DATABASE_URL is unset;
unsupported calls raise NotImplementedError explicitly.
"""

import os
import re
from contextlib import suppress
from datetime import datetime
from typing import Optional

_TABLES = frozenset({"users", "user_skills"})
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")


class DatabaseConnectionError(RuntimeError):
    """Raised when a PostgreSQL connection cannot be established."""


def _quote_ident(name: str) -> str:
    """Validate and quote an SQL identifier; values are never interpolated."""
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return f'"{name}"'


def _adapt_params(params: list) -> list:
    """psycopg does not adapt dict/list by default; wrap JSON values as Jsonb."""
    if not any(isinstance(value, (dict, list)) for value in params):
        return params
    from psycopg.types.json import Jsonb

    return [Jsonb(value) if isinstance(value, (dict, list)) else value for value in params]


class _Result:
    """Mirrors PostgREST's .data / .count / .execute() result shape."""

    def __init__(self, data: list, count: Optional[int] = None):
        self.data, self.count = data, count

    def execute(self):
        return self  # insert() already committed; re-execute must not re-insert


class PostgresSupabaseClient:
    """Drop-in replacement for the Supabase client, backed by PostgreSQL."""

    def __init__(self, token=None, use_service_role=False, dsn=None, connect=None):
        # token/use_service_role keep the factory signature; there is no RLS/Auth here.
        self._token, self._use_service_role = token, use_service_role
        self._dsn = dsn if dsn is not None else os.getenv("DATABASE_URL", "")
        self._connect, self._conn = connect, None

    def _get_conn(self):
        if self._conn is None:
            factory = self._connect
            if factory is None:
                try:
                    import psycopg
                except ImportError as exc:
                    raise DatabaseConnectionError(
                        "psycopg is not installed; install psycopg[binary]") from exc
                factory = lambda: psycopg.connect(self._dsn)  # noqa: E731
            try:
                self._conn = factory()
            except Exception as exc:
                raise DatabaseConnectionError(
                    f"Failed to connect to PostgreSQL: {type(exc).__name__}: {exc}") from exc
        return self._conn

    def _execute(self, sql: str, params: list):
        conn = self._get_conn()
        cur = conn.cursor()
        try:
            cur.execute(sql, _adapt_params(params))
            rows = []
            if cur.description is not None:
                cols = [desc[0] for desc in cur.description]
                rows = [{c: v.isoformat() if isinstance(v, datetime) else v
                         for c, v in zip(cols, row)} for row in cur.fetchall()]
            rowcount = cur.rowcount
            conn.commit()
            return rowcount, rows
        except Exception:
            with suppress(Exception):
                conn.rollback()
            raise
        finally:
            with suppress(Exception):
                cur.close()

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()
    def __del__(self):
        with suppress(Exception):
            self.close()

    def table(self, name: str) -> "QueryBuilder":
        if name not in _TABLES:
            raise ValueError(f"Unknown table: {name}")
        return QueryBuilder(self, name)

    # ── Atomic quota ops: one UPDATE ... RETURNING each ────────────────────
    def _quota_update(self, user_id: str, column: str, delta: str, guard: str = ""):
        sql = (f'UPDATE "users" SET "{column}" = "{column}" {delta} '
               f'WHERE "id" = %s{guard} RETURNING "{column}"')
        _, rows = self._execute(sql, [user_id])
        return rows[0][column] if rows else None

    def consume_task_quota(self, user_id: str) -> Optional[int]:
        return self._quota_update(user_id, "remaining_tasks", "- 1",
                                  ' AND "remaining_tasks" > 0')

    def release_task_quota(self, user_id: str) -> Optional[int]:
        return self._quota_update(user_id, "remaining_tasks", "+ 1")

    def record_task_used(self, user_id: str) -> Optional[int]:
        return self._quota_update(user_id, "total_tasks_used", "+ 1")

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        raise NotImplementedError(
            f"PostgreSQL adapter does not implement client.{name}()")


class QueryBuilder:
    """SQL builder with the same chaining semantics as local_db.QueryBuilder."""

    def __init__(self, client: PostgresSupabaseClient, table: str):
        self._client, self._table = client, _quote_ident(table)
        self._columns, self._conditions, self._orders = "*", [], []
        self._limit, self._write = None, None

    def select(self, columns: Optional[str] = None):
        self._columns = ("*" if not columns or columns.strip() == "*" else
                         ", ".join(_quote_ident(c.strip()) for c in columns.split(",")))
        return self

    def eq(self, column: str, value):
        col = _quote_ident(column)
        self._conditions.append((f"{col} IS NULL", []) if value is None
                                else (f"{col} = %s", [value]))
        return self

    def in_(self, column: str, values):
        col, vals = _quote_ident(column), list(values)
        if not vals:
            raise ValueError("in_() requires at least one value")
        marks = ", ".join(["%s"] * len(vals))
        self._conditions.append((f"{col} IN ({marks})", vals))
        return self

    def order(self, column: str, desc: bool = False):
        self._orders.append(f'{_quote_ident(column)} {"DESC" if desc else "ASC"}')
        return self

    def limit(self, count: int):
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValueError(f"limit must be a non-negative int, got {count!r}")
        self._limit = count
        return self

    def insert(self, data: dict):
        if not data:
            raise ValueError("insert() requires a non-empty row")
        cols = ", ".join(_quote_ident(c) for c in data)
        marks = ", ".join(["%s"] * len(data))
        sql = f"INSERT INTO {self._table} ({cols}) VALUES ({marks}) RETURNING *"
        _, rows = self._client._execute(sql, list(data.values()))
        return _Result(rows, count=len(rows))

    def update(self, data: dict, count: Optional[str] = None):
        if not data:
            raise ValueError("update() requires a non-empty mapping")
        self._write = ("update", data)
        return self

    def delete(self):
        self._write = ("delete", None)
        return self

    def execute(self):
        if self._write is not None:
            return self._execute_write()
        where, params = self._build_where()
        sql = f"SELECT {self._columns} FROM {self._table}{where}"
        if self._orders:
            sql += " ORDER BY " + ", ".join(self._orders)
        if self._limit is not None:
            sql, params = sql + " LIMIT %s", params + [self._limit]
        _, rows = self._client._execute(sql, params)
        return _Result(rows)

    def _build_where(self):
        params = [p for _, cond_params in self._conditions for p in cond_params]
        clause = " AND ".join(cond for cond, _ in self._conditions)
        return (f" WHERE {clause}" if clause else ""), params

    def _execute_write(self):
        action, data = self._write
        self._write = None
        where, params = self._build_where()
        if not where:
            raise ValueError(
                f"Refusing unfiltered {action}() on table {self._table}: "
                "add at least one .eq() / .in_() condition")
        if action == "update":
            sets = ", ".join(f"{_quote_ident(c)} = %s" for c in data)
            sql = f"UPDATE {self._table} SET {sets}{where}"
            rowcount, _ = self._client._execute(sql, list(data.values()) + params)
        else:
            sql = f"DELETE FROM {self._table}{where}"
            rowcount, _ = self._client._execute(sql, params)
        return _Result([], count=rowcount)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        raise NotImplementedError(
            f"PostgreSQL adapter does not implement query.{name}()")
