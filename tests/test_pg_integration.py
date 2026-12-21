"""真实 PostgreSQL 集成测试：需设置 DATABASE_URL，未设置时跳过（离线 pytest 不受影响）。"""

import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (REPO_ROOT, REPO_ROOT / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from scripts.apply_migrations import apply_migrations  # noqa: E402
from storage.database.pg_client import PostgresSupabaseClient  # noqa: E402

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="DATABASE_URL 未设置，跳过真实 PostgreSQL 集成测试"
)


def _uid(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def _phone():
    return f"+86{uuid.uuid4().int % 10**11:011d}"


@pytest.fixture(scope="module")
def pg_client():
    applied = apply_migrations(DATABASE_URL)
    parsed = urlsplit(DATABASE_URL)
    print(f"\n[PG-IT] connected host={parsed.hostname}:{parsed.port or 5432} "
          f"db={parsed.path.lstrip('/')} applied={applied}", flush=True)
    client = PostgresSupabaseClient(dsn=DATABASE_URL)
    yield client
    client.close()


def test_migrations_are_idempotent_and_multi_statement_execute(pg_client):
    first = apply_migrations(DATABASE_URL)
    second = apply_migrations(DATABASE_URL)
    assert "001_init.sql" in first
    assert first == second


def test_multi_statement_execute_with_do_block_works_without_params(pg_client):
    """验证 #95 疑点：psycopg 无参数 execute 可一次执行多条语句（含 DO $$）。"""
    import psycopg

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _multi_probe (n INTEGER);"
                "DO $$ BEGIN "
                "IF to_regclass('pg_temp._multi_probe') IS NULL THEN "
                "RAISE EXCEPTION 'probe table missing'; END IF; "
                "END $$;"
                "INSERT INTO _multi_probe VALUES (1), (2);"
            )
            cur.execute("SELECT count(*) FROM _multi_probe")
            assert cur.fetchone()[0] == 2
        conn.rollback()


def test_insert_users_user_skills_jsonb_and_timestamptz_roundtrip(pg_client):
    user_id, job_id, phone = _uid("user"), _uid("job"), _phone()
    ts = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=timezone.utc)
    pg_client.table("users").insert({
        "id": user_id, "phone": phone, "remaining_tasks": 5, "total_tasks_used": 2,
        "is_active": True, "created_at": ts, "updated_at": ts,
    }).execute()
    skills_data = {"skills": [{"skill_id": "s1", "name": "中文技能", "tags": ["pdf", "pg"],
                               "meta": {"ok": True}}], "version": 1}
    pg_client.table("user_skills").insert({
        "user_id": user_id, "job_id": job_id, "pdf_name": f"{job_id}.pdf",
        "skills_count": 1, "skills_data": skills_data, "status": "completed",
        "zip_storage_key": f"skills/{user_id}/{job_id}/output.zip",
    }).execute()

    row = pg_client.table("user_skills").select("*").eq("job_id", job_id).execute().data[0]
    assert row["skills_data"] == skills_data
    assert row["status"] == "completed"
    updated = {"skills": [], "version": 2}
    pg_client.table("user_skills").update({
        "skills_data": updated, "status": "stopped",
    }).eq("job_id", job_id).execute()
    row = pg_client.table("user_skills").select("*").eq("job_id", job_id).execute().data[0]
    assert row["skills_data"] == updated and row["status"] == "stopped"

    list_data = [{"k": "中文"}, 1, True, None]
    pg_client.table("user_skills").update({"skills_data": list_data}).eq("job_id", job_id).execute()
    row = pg_client.table("user_skills").select("*").eq("job_id", job_id).execute().data[0]
    assert row["skills_data"] == list_data

    user = pg_client.table("users").select("*").eq("id", user_id).execute().data[0]
    assert user["phone"] == phone and user["is_active"] is True
    assert user["remaining_tasks"] == 5 and user["total_tasks_used"] == 2
    assert datetime.fromisoformat(user["created_at"]) == ts
    assert datetime.fromisoformat(user["updated_at"]) == ts


def test_quota_atomic_updates(pg_client):
    user_id = _uid("user")
    pg_client.table("users").insert({
        "id": user_id, "phone": _phone(), "remaining_tasks": 2, "total_tasks_used": 0,
    }).execute()
    assert pg_client.consume_task_quota(user_id) == 1
    assert pg_client.consume_task_quota(user_id) == 0
    assert pg_client.consume_task_quota(user_id) is None  # 守卫 remaining_tasks > 0 挡住
    assert pg_client.release_task_quota(user_id) == 1
    assert pg_client.record_task_used(user_id) == 1
    row = pg_client.table("users").select("*").eq("id", user_id).execute().data[0]
    assert row["remaining_tasks"] == 1 and row["total_tasks_used"] == 1


def test_consume_quota_is_atomic_under_concurrency(pg_client):
    user_id = _uid("user")
    pg_client.table("users").insert({
        "id": user_id, "phone": _phone(), "remaining_tasks": 3, "total_tasks_used": 0,
    }).execute()

    def consume(_):
        client = PostgresSupabaseClient(dsn=DATABASE_URL)
        try:
            return client.consume_task_quota(user_id)
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(consume, range(5)))
    assert sum(result is not None for result in results) == 3
    row = pg_client.table("users").select("remaining_tasks").eq("id", user_id).execute().data[0]
    assert row["remaining_tasks"] == 0
