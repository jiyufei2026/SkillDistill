"""
Local SQLite Database Adapter for PDF2Skills.

Mimics the Supabase client interface (table().select().eq().execute())
so that app.py doesn't need to change when running in local mode.
"""

import os
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import create_engine, Column, String, Integer, Boolean, DateTime, Text, JSON
from sqlalchemy import asc as sa_asc, desc as sa_desc
from sqlalchemy import update as sa_update
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.sql import func


# ── Database setup ──────────────────────────────────────────────────────────

DATA_DIR = Path(os.getenv("LOCAL_DATA_DIR", "data"))
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "app.db"

engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
    echo=False,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


# ── Models (mirrors model.py, standalone for local mode) ────────────────────

class LocalUser(Base):
    __tablename__ = "users"

    id = Column(String(255), primary_key=True)
    phone = Column(String(20), unique=True, nullable=False)
    remaining_tasks = Column(Integer, nullable=False, default=10)
    total_tasks_used = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)


class LocalUserSkill(Base):
    __tablename__ = "user_skills"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(255), nullable=False, index=True)
    job_id = Column(String(255), unique=True, nullable=False)
    pdf_name = Column(String(255), nullable=False)
    skills_count = Column(Integer, nullable=False, default=0)
    skills_data = Column(JSON, nullable=True)
    status = Column(String(50), nullable=False, default="completed")
    zip_storage_key = Column(Text, nullable=True)
    metadata_storage_key = Column(Text, nullable=True)
    original_file_storage_key = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)


# Create tables on import
Base.metadata.create_all(engine)


# ── Query builder (mimics Supabase chaining) ────────────────────────────────

class QueryBuilder:
    """Mimics Supabase's .table().select().eq().execute() chain.

    update()/delete() 只记录意图，真正的写库延迟到 execute()，
    这样 Supabase 风格的 .update(data).eq(...).execute()（先写后过滤）
    与 .eq(...).update(data).execute() 行为一致，不会误伤全表。
    """

    def __init__(self, model_cls, session):
        self._model = model_cls
        self._session = session
        self._query = session.query(model_cls)
        self._order_clauses: list = []
        self._limit: Optional[int] = None
        self._has_filter = False
        self._pending_write: Optional[tuple] = None

    def select(self, columns: Optional[str] = None):
        """Supabase-compatible select() — we ignore column list and return all."""
        return self

    def eq(self, column: str, value: Any):
        self._query = self._query.filter(getattr(self._model, column) == value)
        self._has_filter = True
        return self

    def order(self, column: str, desc: bool = False):
        """按传入列排序（与 Supabase 一致），可多次调用叠加多级排序。

        旧实现忽略 column 且恒按 created_at 排序，导致按其它列排序的调用静默失效。
        """
        self._order_clauses.append((column, desc))
        return self

    def limit(self, count: int):
        """限制返回行数，需配合 order() 才有确定语义（与 Supabase 一致）。"""
        self._limit = count
        return self

    def insert(self, data: dict):
        row = self._model(**data)
        self._session.add(row)
        self._session.commit()
        self._session.refresh(row)
        # Return as a result-like object with .data
        return _InsertResult([_row_to_dict(row)])

    def update(self, data: dict):
        # 只记录待执行更新，条件可能在后续 .eq() 中才追加
        self._pending_write = ("update", data)
        return self

    def delete(self):
        # 只记录待执行删除，条件可能在后续 .eq() 中才追加
        self._pending_write = ("delete", None)
        return self

    def execute(self):
        if self._pending_write is not None:
            return self._execute_write()
        if self._order_clauses:
            for column, is_desc in self._order_clauses:
                col = getattr(self._model, column, None)
                if col is None:
                    raise ValueError(
                        f"Unknown column '{column}' on table "
                        f"'{self._model.__tablename__}'"
                    )
                self._query = self._query.order_by(sa_desc(col) if is_desc else sa_asc(col))
            self._order_clauses = []
        if self._limit is not None:
            self._query = self._query.limit(self._limit)
            self._limit = None
        rows = self._query.all()
        return _SelectResult([_row_to_dict(r) for r in rows])

    def _execute_write(self):
        action, data = self._pending_write
        self._pending_write = None
        # 没有 .eq() 条件时拒绝写库，避免整表被误更新/误删除
        if not self._has_filter:
            raise ValueError(
                f"Refusing unfiltered {action}() on table "
                f"'{self._model.__tablename__}': add at least one .eq() condition"
            )
        if action == "update":
            affected = self._query.update(data, synchronize_session=False)
        else:
            affected = self._query.delete(synchronize_session=False)
        self._session.commit()
        return _WriteResult(affected)


class _SelectResult:
    def __init__(self, data: list):
        self.data = data


class _WriteResult:
    """update()/delete() 的结果；count 为受影响行数。"""

    def __init__(self, count: int):
        self.data: list = []
        self.count = count


class _InsertResult:
    """insert() 的结果，与 Supabase 语义对齐：execute() 返回已落库的行。

    插入在 insert() 调用时即提交（兼容既有"insert 后不调 execute"的调用方），
    execute() 只返回缓存结果，因此重复调用不会重复插入。
    """

    def __init__(self, data: list):
        self.data = data
        self.count = len(data)

    def execute(self):
        return self


def _row_to_dict(row) -> dict:
    """Convert a SQLAlchemy row to a plain dict."""
    result = {}
    for col in row.__table__.columns:
        val = getattr(row, col.name)
        # Convert datetime to ISO string for JSON compatibility
        if isinstance(val, datetime):
            val = val.isoformat()
        result[col.name] = val
    return result


# ── Main client ─────────────────────────────────────────────────────────────

class LocalSupabaseClient:
    """Drop-in replacement for the Supabase client, backed by SQLite."""

    def __init__(self, token: Optional[str] = None, use_service_role: bool = False):
        self._token = token
        self._use_service_role = use_service_role
        self._session = SessionLocal()

    def table(self, name: str):
        model_map = {
            "users": LocalUser,
            "user_skills": LocalUserSkill,
        }
        model_cls = model_map.get(name)
        if model_cls is None:
            raise ValueError(f"Unknown table: {name}")
        return QueryBuilder(model_cls, self._session)

    # ── 配额原子操作 ────────────────────────────────────────────────────────
    # 配额不能用「先 select 再 update」：并发下会互相覆盖，余额还能减成负数。
    # 下面三个方法各自对应一条单语句 UPDATE，放行/归还只认影响行数。

    def consume_task_quota(self, user_id: str) -> Optional[int]:
        """预占 1 个配额：UPDATE ... SET remaining_tasks = remaining_tasks - 1
        WHERE id = ? AND remaining_tasks > 0。

        返回预占后的余额；余额不足或用户不存在返回 None（调用方据此拒绝）。
        """
        return self._atomic_quota_update(
            sa_update(LocalUser)
            .where(LocalUser.id == user_id, LocalUser.remaining_tasks > 0)
            .values(remaining_tasks=LocalUser.remaining_tasks - 1)
            .returning(LocalUser.remaining_tasks)
        )

    def release_task_quota(self, user_id: str) -> Optional[int]:
        """归还 1 个预占配额，返回归还后的余额；用户不存在返回 None。"""
        return self._atomic_quota_update(
            sa_update(LocalUser)
            .where(LocalUser.id == user_id)
            .values(remaining_tasks=LocalUser.remaining_tasks + 1)
            .returning(LocalUser.remaining_tasks)
        )

    def record_task_used(self, user_id: str) -> Optional[int]:
        """成功计次：total_tasks_used + 1，返回累加后的值；用户不存在返回 None。"""
        return self._atomic_quota_update(
            sa_update(LocalUser)
            .where(LocalUser.id == user_id)
            .values(total_tasks_used=LocalUser.total_tasks_used + 1)
            .returning(LocalUser.total_tasks_used)
        )

    def _atomic_quota_update(self, statement) -> Optional[int]:
        """执行单条 UPDATE ... RETURNING 并提交，返回被更新行的新值。

        失败必须显式 rollback：会话是按请求复用的，留着脏事务会让后续语句
        看到失败前的中途状态，甚至把上一笔失败的写入带进下一次提交。
        """
        try:
            row = self._session.execute(statement).first()
            self._session.commit()
        except Exception:
            self._session.rollback()
            raise
        return row[0] if row is not None else None

    def __del__(self):
        try:
            self._session.close()
        except Exception:
            pass
