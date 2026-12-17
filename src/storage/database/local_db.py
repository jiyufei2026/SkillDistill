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

from sqlalchemy import create_engine, Column, String, Integer, Boolean, DateTime, Text, JSON, desc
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
        self._order_desc = False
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
        self._order_desc = desc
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
        if self._order_desc:
            col = getattr(self._model, "created_at", None)
            if col is not None:
                self._query = self._query.order_by(desc(col))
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
    def __init__(self, data: list):
        self.data = data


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

    def __del__(self):
        try:
            self._session.close()
        except Exception:
            pass
