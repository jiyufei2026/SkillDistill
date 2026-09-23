"""
Database Models for PDF2Skills Application

This file defines the database schema for user management and skills storage.
"""

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, JSON, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from typing import Optional
from datetime import datetime
from coze_coding_dev_sdk.database import Base


class User(Base):
    """User information table (extends Supabase Auth)"""
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(255), primary_key=True, comment="User ID (from Supabase Auth)")
    phone: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, comment="Phone number")
    remaining_tasks: Mapped[int] = mapped_column(Integer, nullable=False, default=10, comment="Remaining free tasks")
    total_tasks_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="Total tasks used")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, comment="User status")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, comment="Creation time")
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), onupdate=func.now(), nullable=True, comment="Update time")

    # Indexes
    __table_args__ = (
        Index("ix_users_phone", "phone"),
        Index("ix_users_created_at", "created_at"),
    )


class UserSkill(Base):
    """User skills table"""
    __tablename__ = "user_skills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, comment="Skill record ID")
    user_id: Mapped[str] = mapped_column(String(255), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment="User ID")
    job_id: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, comment="Job ID")
    pdf_name: Mapped[str] = mapped_column(String(255), nullable=False, comment="PDF file name")
    skills_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="Number of skills generated")
    skills_data: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, comment="Skills data (JSON)")
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="completed", comment="Status (processing/completed/failed)")
    zip_storage_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="S3 key for the output ZIP file")
    metadata_storage_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="S3 key for metadata.json")
    original_file_storage_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="S3 key for the original uploaded file")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, comment="Creation time")
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), onupdate=func.now(), nullable=True, comment="Update time")

    # Indexes
    __table_args__ = (
        Index("ix_user_skills_user_id", "user_id"),
        Index("ix_user_skills_job_id", "job_id"),
        Index("ix_user_skills_created_at", "created_at"),
    )


# Health check table (system table, do not modify)
class HealthCheck(Base):
    """Health check table (system table)"""
    __tablename__ = "health_check"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
