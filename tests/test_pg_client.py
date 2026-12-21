"""PostgreSQL 适配器单测：SQL 形态、参数化与选择顺序（全离线，无需真实库）。"""
import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from storage.database.pg_client import (  # noqa: E402
    DatabaseConnectionError, PostgresSupabaseClient, _adapt_params)
class FakeConn:
    """同时充当 connection 与 cursor，记录 (sql, params) 调用。"""
    def __init__(self, columns=None, rows=(), rowcount=0, error=None):
        self.columns, self.rows, self.rowcount = columns, list(rows), rowcount
        self.log, self.commits, self.rollbacks = [], 0, 0
        self.description = [(c,) for c in columns] if columns else None
        self.error = error
    def cursor(self): return self
    def execute(self, sql, params):
        if self.error is not None: raise self.error
        self.log.append((sql, list(params)))
    def fetchall(self): return self.rows
    def commit(self): self.commits += 1
    def rollback(self): self.rollbacks += 1
    def close(self): pass
def _client(**kw):
    conn = FakeConn(**kw)
    return PostgresSupabaseClient(dsn="postgresql://u:p@h/db", connect=lambda: conn), conn
def test_select_eq_in_order_limit_parameterized():
    evil = "x'; DROP TABLE users; --"
    client, conn = _client(columns=["id"], rows=[(1,)])
    result = (client.table("user_skills").select("id, job_id")
              .eq("user_id", evil).eq("status", "completed")
              .order("created_at", desc=True).order("id").limit(5).execute())
    assert conn.log == [(
        'SELECT "id", "job_id" FROM "user_skills" '
        'WHERE "user_id" = %s AND "status" = %s '
        'ORDER BY "created_at" DESC, "id" ASC LIMIT %s',
        [evil, "completed", 5])]
    assert result.data == [{"id": 1}] and conn.commits == 1 and evil not in conn.log[0][0]
    client.table("users").select("*").in_("id", [evil, "b"]).execute()
    assert conn.log[-1] == ('SELECT * FROM "users" WHERE "id" IN (%s, %s)', [evil, "b"])
    with pytest.raises(ValueError): client.table("users").select("*").in_("id", [])
    with pytest.raises(ValueError): client.table("users").update({"x": 1}).in_("id", [])
    with pytest.raises(ValueError): client.table("users").delete().in_("id", [])
    assert len(conn.log) == 2
def test_insert_returns_row_and_execute_does_not_reinsert():
    client, conn = _client(columns=["id"], rows=[("u1",)], rowcount=1)
    result = client.table("users").insert({"id": "u1"})
    assert conn.log == [('INSERT INTO "users" ("id") VALUES (%s) RETURNING *', ["u1"])]
    assert result.data == [{"id": "u1"}]
    assert result.execute() is result and len(conn.log) == 1
def test_update_delete_shapes_and_unfiltered_guard():
    client, conn = _client(rowcount=2)
    result = client.table("user_skills").update({"status": "stopped"}, count="exact").eq("job_id", "j1").execute()
    assert conn.log[-1] == (
        'UPDATE "user_skills" SET "status" = %s WHERE "job_id" = %s', ["stopped", "j1"])
    assert result.count == 2 and result.data == []
    result = client.table("user_skills").delete().eq("job_id", "j1").execute()
    assert conn.log[-1] == ('DELETE FROM "user_skills" WHERE "job_id" = %s', ["j1"])
    assert result.count == 2
    for chain in (client.table("users").update({"remaining_tasks": 0}),
                  client.table("users").delete()):
        with pytest.raises(ValueError):
            chain.execute()
    assert len(conn.log) == 2
def test_atomic_quota_ops_are_single_statement():
    cases = (
        ("consume_task_quota", "remaining_tasks", "- 1", ' AND "remaining_tasks" > 0'),
        ("release_task_quota", "remaining_tasks", "+ 1", ""),
        ("record_task_used", "total_tasks_used", "+ 1", ""),
    )
    for method, col, delta, guard in cases:
        client, conn = _client(columns=[col], rows=[(9,)])
        assert getattr(client, method)("u1") == 9
        assert conn.log[-1] == (
            f'UPDATE "users" SET "{col}" = "{col}" {delta} '
            f'WHERE "id" = %s{guard} RETURNING "{col}"', ["u1"])
        assert conn.commits == 1
    empty, _ = _client(columns=["remaining_tasks"], rows=[])
    assert empty.consume_task_quota("u1") is None
def test_adapt_params_scalars_unchanged_and_json_wrapped():
    scalars = ["text", None, 7, True]
    assert _adapt_params(scalars) == scalars
    pytest.importorskip("psycopg.types.json")
    from psycopg.types.json import Jsonb
    adapted = _adapt_params([{"a": 1}, [1, 2], "text", None, 7, True])
    assert isinstance(adapted[0], Jsonb) and isinstance(adapted[1], Jsonb)
    assert adapted[0].obj == {"a": 1} and adapted[1].obj == [1, 2]
    assert adapted[2:] == ["text", None, 7, True]
def test_unsupported_calls_raise_explicitly():
    client, _ = _client()
    with pytest.raises(NotImplementedError): client.rpc("fn", {})
    with pytest.raises(NotImplementedError): client.table("users").select("*").upsert({"id": 1})
    with pytest.raises(ValueError): client.table("users; DROP TABLE users").select("*")
    with pytest.raises(ValueError): client.table("users").eq("id = 1; --", "x")
def test_execute_error_rolls_back_and_reraises():
    err = RuntimeError("boom")
    client, conn = _client(error=err)
    with pytest.raises(RuntimeError, match="boom") as caught:
        client.table("users").select("*").execute()
    assert caught.value is err
    assert conn.rollbacks == 1 and conn.commits == 0
def test_connection_failure_raises_clear_exception():
    def boom():
        raise OSError("connection refused")
    client = PostgresSupabaseClient(dsn="postgresql://x/y", connect=boom)
    with pytest.raises(DatabaseConnectionError, match="Failed to connect to PostgreSQL"): client.table("users").select("*").execute()
def test_database_url_takes_precedence_and_rolls_back(app_module, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/db")
    assert isinstance(app_module.get_supabase_client(), PostgresSupabaseClient)
    monkeypatch.delenv("DATABASE_URL")
    client = app_module.get_supabase_client(use_service_role=True)
    assert type(client).__name__ == "LocalSupabaseClient"
