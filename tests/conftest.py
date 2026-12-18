"""pytest 公共夹具。

设计要点：
- app.py 在导入期就会读取环境变量并创建 data/.secret_key，因此环境变量必须在
  import 之前设置，夹具使用 session 作用域，并在导入时把工作目录切到临时目录，
  避免把 data/ 产物写进仓库。
- 进程内使用 Flask test_client，配合 tests/stubs 里的 Coze / supabase 替身，
  全程离线（LLM 指向本地不可用端口，走代码内置兜底）。
"""

import importlib
import io
import os
import random
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
STUBS_DIR = TESTS_DIR / "stubs"

# 离线默认环境；可在用例中通过 app_env 覆盖
DEFAULT_ENV = {
    "USE_LOCAL_DB": "true",
    "USE_LOCAL_STORAGE": "true",
    "DEV_MODE": "true",
    "USE_LOCAL_LLM": "true",
    "DEEPSEEK_API_KEY": "dummy",
    "DEEPSEEK_BASE_URL": "http://127.0.0.1:9/v1",
}

def _random_phone() -> str:
    """生成 11 位手机号，保证每个用例都是新用户；默认环境下没有任何管理员。"""
    return "1" + "".join(random.choice("0123456789") for _ in range(10))


@pytest.fixture(scope="session")
def app_module(tmp_path_factory):
    """导入 app 模块（session 级，只导入一次）。"""
    data_dir = tmp_path_factory.mktemp("skilldistill-data")
    cwd_dir = tmp_path_factory.mktemp("skilldistill-cwd")

    for key, value in DEFAULT_ENV.items():
        os.environ[key] = value
    os.environ["LOCAL_DATA_DIR"] = str(data_dir)

    for path in (str(REPO_ROOT), str(STUBS_DIR)):
        if path not in sys.path:
            sys.path.insert(0, path)

    old_cwd = os.getcwd()
    os.chdir(cwd_dir)
    try:
        module = importlib.import_module("app")
    finally:
        os.chdir(old_cwd)
    return module


@pytest.fixture(scope="session")
def flask_app(app_module):
    return app_module.app


@pytest.fixture
def client(flask_app):
    return flask_app.test_client()


@pytest.fixture
def app_env(monkeypatch, app_module):
    """按需覆盖环境变量，并同步 app 模块里的模块级常量（如 DEV_MODE）。"""

    def _apply(**overrides):
        for key, value in overrides.items():
            text = str(value)
            monkeypatch.setenv(key, text)
            if key == "DEV_MODE":
                # app.py 在导入期把 DEV_MODE 固化成模块常量，仅改 env 不生效
                monkeypatch.setattr(app_module, "DEV_MODE", text.lower() in ("1", "true", "yes"))
            elif key == "ADMIN_PHONES":
                # 同步模块级 ADMIN_PHONES 集合；空字符串表示没有任何管理员
                monkeypatch.setattr(
                    app_module,
                    "ADMIN_PHONES",
                    {
                        app_module._normalize_phone(p)
                        for p in text.split(",")
                        if p.strip()
                    },
                )
        return overrides

    return _apply


@pytest.fixture(autouse=True)
def reset_send_code_rate_limits(app_module):
    """每个用例前后清空 send-code 频控计数，避免跨用例互相影响。"""
    app_module.reset_rate_limits()
    yield
    app_module.reset_rate_limits()


@pytest.fixture
def phone_factory():
    return _random_phone


@pytest.fixture
def dev_login(client, phone_factory):
    """DEV 模式登录，返回 (token, user)。"""

    def _login(phone=None):
        phone = phone or phone_factory()
        resp = client.post("/api/auth/send-code", json={"phone": phone})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": "123456"})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        return body["token"], body["user"]

    return _login


@pytest.fixture
def small_pdf():
    """生成一个含真实章节结构的最小 PDF，避免依赖外部样例文件。

    每个章节必须有足够多的正文行：只有标题 + 一行正文的 PDF 会被章节检测
    当成无效章节丢弃，产出 0 章节——那属于「空结果」样本，不能代表正常流程。
    """
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 760, "Chapter 1: Skeleton Test Chapter")
    y = 730
    for i in range(1, 19):
        c.drawString(
            72, y, f"Paragraph {i}: This sentence exists to exercise the upload pipeline."
        )
        y -= 16
    c.showPage()
    c.save()
    return buf.getvalue()


@pytest.fixture
def db_client(app_module):
    """本地 SQLite 适配器（USE_LOCAL_DB=true 时的 LocalSupabaseClient）。"""
    from storage.database.local_db import LocalSupabaseClient

    client = LocalSupabaseClient(use_service_role=True)
    yield client
    client._session.close()


@pytest.fixture
def unique_id():
    counter = {"n": 0}

    def _make(prefix="user"):
        counter["n"] += 1
        return f"{prefix}-{random.randint(100000, 999999)}-{counter['n']}"

    return _make
