"""coze_coding_dev_sdk.database 的测试替身：只提供 SQLAlchemy 声明式基类。"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """与真实 SDK 一致的声明式基类，供 src/storage/database/model.py 定义表结构。"""
