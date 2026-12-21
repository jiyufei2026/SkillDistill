"""路由契约测试：把 API.md 描述的行为固化成可执行断言。

设计依据（路由 × 契约）。「鉴权」列 = 是否需要 `Authorization: Bearer <token>`；
「成功」列为成功状态码；「错误」列为 API.md 记录的其它状态码；「API.md」列标注
文档章节，`—` 表示该路由文档未描述（实现先行，用例只锚定可观察契约）。

| 路由 | 方法 | 鉴权 | 成功 | 错误 | 关键响应字段 | API.md |
|------|------|------|------|------|--------------|--------|
| `/` | GET | 否 | 200 text/html | — | HTML 页面首字节 `<!DOCTYPE html` | — |
| `/api/auth/send-code` | POST | 否 | 200 | 400 空/格式、429 频控、500 短信未配置 | success, dev_code, dev_mode, expires_in, error, retry_after | 1.1 |
| `/api/auth/verify-code` | POST | 否 | 200 | 400 缺参、401 INVALID_TOKEN、500 SERVER_ERROR | success, token, user{id,phone,remaining_tasks,total_tasks_used}, dev_mode, code | 1.2 |
| `/api/auth/logout` | POST | 是 | 200 | 400 未提供 token | success, message | 1.3 |
| `/api/user/status` | GET | 是 | 200 | 400 未提供 token、401 无效 token | success, user{id,phone,remaining_tasks,total_tasks_used} | 2.1 |
| `/api/user/skills` | GET | 是 | 200 | 400 未提供 token、401 无效 token | success, skills[].job_id/pdf_name/skills_count/status | 2.2 |
| `/api/upload` | POST | 是 | 200 | 401 未认证、403 配额、400 无文件/格式 | job_id, status=queued, message, remaining_tasks | 3.1 |
| `/api/status/<job_id>` | GET | 是 | 200 | 401 未认证、404 不存在/非本人 | job_id, status, progress, current_step, filename, download_url, error | 3.2 |
| `/api/stop/<job_id>` | POST | 是 | 200 | 401 未认证、404 不存在/非本人、400 状态不允许 | success, job_id | 3.3 |
| `/api/delete/<job_id>` | DELETE | 是 | 200 | 401 未认证、404 不存在/非本人 | job_id, message | 3.4 |
| `/download/<job_id>` | GET | 是 | 200 JSON 或 ZIP 流 | 401、403、404、400 未完成 | download_url, filename | 4.1 |
| `/api/local-download/<path>` | GET | 是 | 200 文件流 | 401、403 非本人/越权路径、404 | 文件二进制 | 4.1 |
| `/api/metadata/<job_id>` | GET | 是 | 200 | 401、403、404、400 未完成 | source, total_skills, generated_at, language | 4.2 |
| `/api/skill/<job_id>/<skill_file>` | GET | 是 | 200 text/plain | 401、403、400 非法路径、404 | SKILL.md 原文 | 4.3 |
| `/api/featured-skills` | GET | 可选 | 200 | — | success, skills[].skill_id/name/description/source | 4.4 |
| `/api/jobs` | GET | 是 | 200 裸数组 | 401 | job_id, status, filename, progress, current_step | — |

覆盖切分（避免重复已有用例；补的只是缺口）：

- **新覆盖**（此前无用例）：`/`、`/api/auth/logout`、`/api/user/skills`、
  `/api/featured-skills`、`/api/upload` 的 400/403 分支、`/api/status` 的成功字段。
- **补齐**（`test_auth` / `test_pipeline` / `test_result_routes_auth` /
  `test_job_control_auth` / `test_jobs_endpoint` 已覆盖 401/403/404/200 主路径，
  这里只补缺席的错误分支与字段断言）：`/api/upload` 成功字段、`/api/status`
  404、`/api/stop` 400、`/api/delete` 成功字段、`/download` 400/404、
  `/api/local-download` 404、`/api/metadata` 400/404、`/api/skill` 400/404。
- **不重复**：频控 429、verify-code 各类 401 code、逐路由跨用户 403、
  `/api/jobs` 字段白名单与归属隔离均已由现有用例覆盖，本文件不再重写，
  仅在对应契约用例中顺带断言状态码，保持「每条路由三段式（未认证/成功/错误）」
  的可读性。

已知偏差用 `pytest.mark.xfail(strict=True)` 锚定，详见各用例 reason；
不为了全绿而把断言放宽到当前实现（严格模式下修复后会自动转 XPASS 提醒摘标记）。

另有一处**文档自身不一致**，不标 xfail（实现按分路由表格执行，更符合语义）：

- API.md 5.1 声明「认证失败统一响应」缺 token 为 `400 {"error": "No token provided"}`，
  但 3.x/4.x 分路由表格把未认证记为 `401`。实现上 `/api/user/status`、
  `/api/user/skills`、`/api/auth/logout` 走 400，而 `/api/upload`、`/download`、
  `/api/metadata`、`/api/skill`、`/api/stop`、`/api/delete`、`/api/local-download`、
  `/api/jobs` 走 `401 {"error": "Authentication required"}`（与分路由表格一致）。
  本文件按分路由表格断言；建议后续把 5.1 改成「缺 token：401，文案按路由」。
"""

import io
import json
import os
import shutil
import time
import uuid
from pathlib import Path

import pytest

EPUB_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sample.epub"


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------

def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _new_job_id(prefix):
    return f"contract-{prefix}-{uuid.uuid4()}"


def _create_job(app_module, job_id, user_id, status="processing", **extra):
    """在 job store 中登记任务，返回任务输出目录（不自动创建）。"""
    data = {
        "status": status,
        "filename": "book.pdf",
        "progress": 10,
        "current_step": "处理中",
        "user_id": user_id,
    }
    data.update(extra)
    assert app_module.job_store.create(job_id, data), f"任务创建失败: {job_id}"
    return app_module.OUTPUT_FOLDER / job_id


def _cleanup_job(app_module, job_id):
    app_module.job_store.delete(job_id)
    shutil.rmtree(app_module.OUTPUT_FOLDER / job_id, ignore_errors=True)


def _completed_output(app_module, job_id, with_metadata=True, with_zip=True):
    """造一个已完成任务的输出目录（metadata.json / skills_output.zip / SKILL.md）。"""
    output_dir = app_module.OUTPUT_FOLDER / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    if with_metadata:
        (output_dir / "metadata.json").write_text(
            json.dumps(
                {
                    "source": "book.pdf",
                    "total_skills": 2,
                    "generated_at": "2026-01-01T00:00:00",
                    "language": "en",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    (output_dir / "SKILL.md").write_text("# demo skill\n", encoding="utf-8")
    if with_zip:
        (output_dir / "skills_output.zip").write_bytes(b"PK\x03\x04 contract zip")
    return output_dir


def _local_storage_key(user_id, job_id, name="book.pdf"):
    """在本地存储根目录造一个属于该用户的文件，返回相对 key。"""
    root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    path = root / "uploads" / user_id / job_id / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"PK\x03\x04 local zip")
    return f"uploads/{user_id}/{job_id}/{name}"


def _cleanup_local(user_id, job_id):
    root = Path(os.environ["LOCAL_DATA_DIR"]) / "storage"
    shutil.rmtree(root / "uploads" / user_id / job_id, ignore_errors=True)


def _insert_skill_row(app_module, user_id, job_id, skills, pdf_name="book.pdf"):
    """向 user_skills 表插入一条已完成记录（本地 SQLite 模式）。"""
    client = app_module.get_supabase_client(use_service_role=True)
    client.table("user_skills").insert({
        "user_id": user_id,
        "job_id": job_id,
        "pdf_name": pdf_name,
        "skills_count": len(skills),
        "skills_data": {"skills": skills},
        "status": "completed",
    }).execute()
    return client


def _wait_terminal(client, job_id, headers, timeout=180):
    """轮询 /api/status 直到终态（轮询 + 死线，不依赖固定 sleep）。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/api/status/{job_id}", headers=headers)
        if resp.status_code == 404:
            return {"status": "deleted"}
        assert resp.status_code == 200, resp.get_data(as_text=True)
        last = resp.get_json()
        if last["status"] in ("completed", "failed", "stopped"):
            return last
        time.sleep(0.05)
    pytest.fail(f"任务 {job_id} 未在 {timeout}s 内进入终态: {last}")


# ---------------------------------------------------------------------------
# `/`、静态首页
# ---------------------------------------------------------------------------

def test_root_serves_spa_without_auth(client):
    """`/` 无需鉴权直接返回单页应用 HTML。"""
    resp = client.get("/")

    assert resp.status_code == 200
    assert "text/html" in resp.headers["Content-Type"]
    assert resp.data.lstrip().startswith(b"<!DOCTYPE html")


# ---------------------------------------------------------------------------
# 认证接口
# ---------------------------------------------------------------------------

def test_send_code_contract(client, phone_factory):
    """POST /api/auth/send-code：400 缺参/格式无效，200 开发模式返回固定码。"""
    # 错误分支一：手机号为空（test_auth 已断言状态码，这里补 error 字段）
    resp = client.post("/api/auth/send-code", json={})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Phone number is required"

    # 错误分支二：格式无效
    resp = client.post("/api/auth/send-code", json={"phone": "123"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Please enter a valid 11-digit mobile number"

    # 成功：无 token 也能调用，开发模式返回 dev_code / dev_mode
    resp = client.post("/api/auth/send-code", json={"phone": phone_factory()})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["dev_mode"] is True
    assert body["dev_code"] == "123456"


def test_send_code_without_json_body_returns_400(client):
    """无 JSON 请求体时按缺参返回 400 固定文案，不能是 500 或回显内部异常。"""
    resp = client.post("/api/auth/send-code")

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Phone number is required"
    raw = resp.get_data(as_text=True)
    assert "Unsupported Media Type" not in raw
    assert "Traceback" not in raw


def test_verify_code_without_json_body_returns_400(client):
    """verify-code 同样不能因缺 JSON 体把 415/异常兜底成 500 并回显。"""
    resp = client.post("/api/auth/verify-code")

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "手机号和验证码是必填项"
    raw = resp.get_data(as_text=True)
    assert "Unsupported Media Type" not in raw
    assert "Traceback" not in raw


def test_verify_code_contract(client, phone_factory):
    """POST /api/auth/verify-code：400 缺参、401 INVALID_TOKEN、200 发 token。"""
    # 未认证（公开路由）：缺参走 400，而不是认证类的 401
    resp = client.post("/api/auth/verify-code", json={"phone": phone_factory()})
    assert resp.status_code == 400
    assert "error" in resp.get_json()

    # 错误分支：开发模式下验证码错误返回 401 + code=INVALID_TOKEN
    phone = phone_factory()
    client.post("/api/auth/send-code", json={"phone": phone})
    resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": "000000"})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "INVALID_TOKEN"

    # 成功：token + user 四字段 + dev_mode
    resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": "123456"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["token"].startswith("dev_token_")
    assert body["dev_mode"] is True
    assert set(body["user"]) >= {"id", "phone", "remaining_tasks", "total_tasks_used"}


def test_logout_contract(client, dev_login):
    """POST /api/auth/logout：无 token 400，带 token 200。"""
    # 未认证：缺 token 返回 400（API.md 1.3）
    resp = client.post("/api/auth/logout")
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "No token provided"

    token, _user = dev_login()
    resp = client.post("/api/auth/logout", headers=_auth(token))
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["message"] == "Logged out successfully"


def test_logout_invalidates_token(client, dev_login):
    """登出后同一 token 访问受保护接口必须 401（DEV token 也要真失效）。"""
    token, _user = dev_login()
    assert client.get("/api/user/status", headers=_auth(token)).status_code == 200
    assert client.post("/api/auth/logout", headers=_auth(token)).status_code == 200

    assert client.get("/api/user/status", headers=_auth(token)).status_code == 401
    assert client.get("/api/user/skills", headers=_auth(token)).status_code == 401


def test_logout_without_json_body_does_not_500(client, dev_login):
    """logout 不解析请求体：缺体仍是 400/200，不能变成 500。"""
    resp = client.post("/api/auth/logout", content_type="application/json")
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "No token provided"

    token, _user = dev_login()
    resp = client.post("/api/auth/logout", headers=_auth(token), content_type="application/json")
    assert resp.status_code == 200


def test_logout_forged_tokens_not_remembered(client, app_module):
    """未认证/伪造 token 连打 logout：仍幂等返回成功，但不写入撤销名单。"""
    before = len(app_module.revoked_tokens)

    for _ in range(50):
        resp = client.post("/api/auth/logout", headers=_auth("forged-" + uuid.uuid4().hex))
        assert resp.status_code == 200

    assert len(app_module.revoked_tokens) == before
    assert len(app_module._revoked_tokens_order) == before


def test_revoked_tokens_evict_oldest_when_over_limit(
    client, app_module, dev_login, monkeypatch
):
    """撤销名单到上限后按 FIFO 淘汰最旧 token，不会无限增长。"""
    monkeypatch.setattr(app_module, "MAX_REVOKED_TOKENS", 2)

    tokens = [dev_login()[0] for _ in range(3)]
    for token in tokens:
        assert client.post("/api/auth/logout", headers=_auth(token)).status_code == 200

    assert len(app_module.revoked_tokens) <= 2
    # 最旧的一条被淘汰后重新可用，最近两条仍是已撤销状态
    assert client.get("/api/user/status", headers=_auth(tokens[0])).status_code == 200
    assert client.get("/api/user/status", headers=_auth(tokens[1])).status_code == 401
    assert client.get("/api/user/status", headers=_auth(tokens[2])).status_code == 401


@pytest.mark.parametrize(
    "phone",
    [
        "+abcdef",
        "+86",
        "+861380013800",
        "+86138001380001",
        "8613800138000",
        "1380013800a",
        13800138000,
    ],
)
def test_send_code_rejects_invalid_phone(client, phone):
    """伪前缀/长度不对/含非数字/非字符串一律 400，不进入发码流程。"""
    resp = client.post("/api/auth/send-code", json={"phone": phone})

    assert resp.status_code == 400
    body = resp.get_json()
    assert body["error"] == "Please enter a valid 11-digit mobile number"
    assert "dev_code" not in body


def test_send_code_accepts_plus_86_prefixed_phone(client, phone_factory):
    """合法号码带 +86 前缀应被接受，并在开发模式返回固定验证码。"""
    phone = "+86" + phone_factory()

    resp = client.post("/api/auth/send-code", json={"phone": phone})

    assert resp.status_code == 200
    assert resp.get_json()["dev_mode"] is True


def test_verify_code_rejects_invalid_phone_without_creating_user(client, db_client):
    """verify-code 的非法号码同样 400，且不落库建用户。"""
    resp = client.post("/api/auth/verify-code", json={"phone": "+abcdef", "token": "123456"})

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "请输入正确的11位手机号"
    rows = db_client.table("users").select("*").eq("phone", "+abcdef").execute().data
    assert rows == []


# ---------------------------------------------------------------------------
# 用户接口
# ---------------------------------------------------------------------------

def test_user_status_contract(client, dev_login):
    """GET /api/user/status：400 缺 token、401 无效 token、200 返回四项用户字段。"""
    resp = client.get("/api/user/status")
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "No token provided"

    resp = client.get("/api/user/status", headers=_auth("not-a-real-token"))
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "Invalid token"

    token, user = dev_login()
    resp = client.get("/api/user/status", headers=_auth(token))
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["user"]["id"] == user["id"]
    assert set(body["user"]) >= {"id", "phone", "remaining_tasks", "total_tasks_used"}


def test_user_skills_contract(client, app_module, dev_login):
    """GET /api/user/skills：400/401 鉴权分支，200 返回本用户已完成技能。"""
    resp = client.get("/api/user/skills")
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "No token provided"

    resp = client.get("/api/user/skills", headers=_auth("not-a-real-token"))
    assert resp.status_code == 401

    token, user = dev_login()
    job_id = _new_job_id("skills")
    db = _insert_skill_row(
        app_module,
        user["id"],
        job_id,
        [{"skill_id": "demo", "name": "Demo", "description": "d"}],
    )
    try:
        resp = client.get("/api/user/skills", headers=_auth(token))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert isinstance(body["skills"], list)

        matched = [s for s in body["skills"] if s.get("job_id") == job_id]
        assert matched, "本人已完成任务应出现在技能列表中"
        row = matched[0]
        assert row["pdf_name"] == "book.pdf"
        assert row["skills_count"] == 1
        assert row["status"] == "completed"
    finally:
        db.table("user_skills").delete().eq("job_id", job_id).execute()


def test_user_skills_lists_stopped_job(client, app_module, dev_login):
    token, user = dev_login()
    job_id = _new_job_id("skills-stopped")
    _create_job(app_module, job_id, user["id"], status="stopped", progress=40)
    try:
        body = client.get("/api/user/skills", headers=_auth(token)).get_json()

        statuses = {s.get("job_id"): s.get("status") for s in body["skills"]}
        assert statuses.get(job_id) == "stopped"
    finally:
        _cleanup_job(app_module, job_id)


# ---------------------------------------------------------------------------
# 文件处理接口
# ---------------------------------------------------------------------------

def test_upload_success_contract(client, dev_login, small_pdf):
    """POST /api/upload：成功返回 job_id/status/message/remaining_tasks。"""
    token, _user = dev_login()
    headers = _auth(token)

    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(small_pdf), "contract.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    job_id = body["job_id"]
    try:
        assert body["status"] == "queued"
        assert body["message"] == "File uploaded successfully. Processing started."
        assert body["remaining_tasks"] == 9
    finally:
        # 等后台线程收敛再删除，避免删除与收尾竞争
        _wait_terminal(client, job_id, headers)
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_upload_error_branches(client, app_module, dev_login, small_pdf):
    """POST /api/upload：401 未认证、400 缺文件/格式、403 配额用尽。"""
    resp = client.post(
        "/api/upload",
        data={"file": (io.BytesIO(small_pdf), "contract.pdf")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "Authentication required"

    token, _user = dev_login()
    headers = _auth(token)
    resp = client.post("/api/upload", headers=_auth("not-a-real-token"), data={},
                       content_type="multipart/form-data")
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "Invalid token"

    resp = client.post("/api/upload", headers=headers, data={},
                       content_type="multipart/form-data")
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "No file provided"

    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(b"plain text"), "notes.txt")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Only PDF files are allowed"

    # 配额用尽：把该用户剩余任务置 0（管理员除外）
    token_quota, user_quota = dev_login()
    db = app_module.get_supabase_client(use_service_role=True)
    db.table("users").update({"remaining_tasks": 0}).eq("id", user_quota["id"]).execute()
    resp = client.post(
        "/api/upload",
        headers=_auth(token_quota),
        data={"file": (io.BytesIO(small_pdf), "contract.pdf")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 403
    body = resp.get_json()
    assert body["remaining_tasks"] == 0
    assert "error" in body


def test_upload_rejects_epub_without_side_effects(client, app_module, dev_login):
    """POST /api/upload：EPUB 返回 400，且不建 job、不扣配额、不写存储对象。"""
    token, user = dev_login()
    headers = _auth(token)

    db = app_module.get_supabase_client(use_service_role=True)

    def _quota():
        row = db.table("users").select("*").eq("id", user["id"]).execute().data[0]
        return row["remaining_tasks"], row["total_tasks_used"]

    before_quota = _quota()
    before_jobs = set(app_module.job_store.list_jobs())
    before_uploads = {p.name for p in app_module.UPLOAD_FOLDER.glob("*")}
    user_upload_dir = (
        Path(os.environ["LOCAL_DATA_DIR"]) / "storage" / "uploads" / user["id"]
    )
    before_user_objects = (
        {p for p in user_upload_dir.rglob("*") if p.is_file()}
        if user_upload_dir.exists()
        else set()
    )

    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(EPUB_FIXTURE.read_bytes()), "book.epub")},
        content_type="multipart/form-data",
    )

    assert resp.status_code == 400, resp.get_data(as_text=True)
    body = resp.get_json()
    assert "EPUB" in body["error"] and "PDF" in body["error"]
    assert "job_id" not in body

    assert set(app_module.job_store.list_jobs()) == before_jobs
    assert {p.name for p in app_module.UPLOAD_FOLDER.glob("*")} == before_uploads
    assert _quota() == before_quota
    after_user_objects = (
        {p for p in user_upload_dir.rglob("*") if p.is_file()}
        if user_upload_dir.exists()
        else set()
    )
    assert after_user_objects == before_user_objects


def test_status_contract(client, app_module, dev_login):
    """GET /api/status/<job_id>：401 未认证；404 不存在/非本人；200 返回进度字段。"""
    # 未认证：401，且未知 id 也不能借响应差异探测任务是否存在
    unknown = _new_job_id("status-unknown")
    resp = client.get(f"/api/status/{unknown}")
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "Authentication required"

    token, user = dev_login()
    # 已认证但任务不存在：404
    resp = client.get(f"/api/status/{unknown}", headers=_auth(token))
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "Job not found"

    job_id = _new_job_id("status")
    _create_job(app_module, job_id, user["id"], status="queued", progress=0,
                current_step="Waiting to start...")
    try:
        # 他人任务：与不存在完全同响应（不泄露存在性）
        other_token, _other = dev_login()
        other = client.get(f"/api/status/{job_id}", headers=_auth(other_token))
        missing = client.get(f"/api/status/{unknown}", headers=_auth(other_token))
        assert other.status_code == missing.status_code == 404
        assert other.get_data() == missing.get_data()

        resp = client.get(f"/api/status/{job_id}", headers=_auth(token))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["job_id"] == job_id
        assert body["status"] == "queued"
        assert body["progress"] == 0
        assert body["current_step"] == "Waiting to start..."
        assert body["filename"] == "book.pdf"
    finally:
        _cleanup_job(app_module, job_id)

    job_id = _new_job_id("status-done")
    _completed_output(app_module, job_id)
    _create_job(app_module, job_id, user["id"], status="completed", progress=100,
                current_step="处理完成",
                output_file=str(app_module.OUTPUT_FOLDER / job_id / "skills_output.zip"),
                download_url=f"/download/{job_id}")
    try:
        body = client.get(f"/api/status/{job_id}", headers=_auth(token)).get_json()
        assert body["status"] == "completed"
        assert body["download_url"] == f"/download/{job_id}"
    finally:
        _cleanup_job(app_module, job_id)


def test_stop_contract(client, app_module, dev_login):
    """POST /api/stop/<job_id>：401 未认证、404 不存在、400 状态不允许、200 成功。"""
    job_id = _new_job_id("stop")
    assert client.post(f"/api/stop/{job_id}").status_code == 401

    token, user = dev_login()
    headers = _auth(token)
    unknown = _new_job_id("stop-unknown")
    resp = client.post(f"/api/stop/{unknown}", headers=headers)
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "Job not found"

    # 错误分支：已完成任务不允许停止
    _completed_output(app_module, job_id)
    _create_job(app_module, job_id, user["id"], status="completed", progress=100)
    try:
        resp = client.post(f"/api/stop/{job_id}", headers=headers)
        assert resp.status_code == 400
        assert "cannot be stopped" in resp.get_json()["error"]
    finally:
        _cleanup_job(app_module, job_id)

    # 成功：处理中任务置 stopped
    job_id = _new_job_id("stop-ok")
    _create_job(app_module, job_id, user["id"], status="processing")
    try:
        resp = client.post(f"/api/stop/{job_id}", headers=headers)
        assert resp.status_code == 200
        assert resp.get_json() == {"success": True, "job_id": job_id}
        assert app_module.job_store.get(job_id)["status"] == "stopped"
    finally:
        _cleanup_job(app_module, job_id)


def test_delete_contract(client, app_module, dev_login):
    """DELETE /api/delete/<job_id>：401 未认证、404 不存在、200 返回 job_id+message。"""
    job_id = _new_job_id("delete")
    assert client.delete(f"/api/delete/{job_id}").status_code == 401

    token, user = dev_login()
    headers = _auth(token)
    resp = client.delete(f"/api/delete/{_new_job_id('delete-unknown')}", headers=headers)
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "Job not found"

    output_dir = _create_job(app_module, job_id, user["id"], status="queued")
    output_dir.mkdir(parents=True, exist_ok=True)
    resp = client.delete(f"/api/delete/{job_id}", headers=headers)
    assert resp.status_code == 200
    assert resp.get_json() == {"job_id": job_id, "message": "Job deleted successfully"}
    assert app_module.job_store.contains(job_id) is False
    assert not output_dir.exists()


# ---------------------------------------------------------------------------
# 结果获取接口
# ---------------------------------------------------------------------------

def test_download_contract(client, app_module, dev_login):
    """/download/<job_id>：401 未认证、400 未完成、404 输出缺失、200 ZIP。"""
    job_id = _new_job_id("download")
    assert client.get(f"/download/{job_id}").status_code == 401

    token, user = dev_login()
    headers = _auth(token)

    _create_job(app_module, job_id, user["id"], status="processing")
    try:
        resp = client.get(f"/download/{job_id}", headers=headers)
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Processing not completed"
    finally:
        _cleanup_job(app_module, job_id)

    # 已完成但输出文件缺失
    job_id = _new_job_id("download-missing")
    output_dir = _completed_output(app_module, job_id, with_zip=False)
    _create_job(app_module, job_id, user["id"], status="completed", progress=100,
                output_file=str(output_dir / "skills_output.zip"))
    try:
        resp = client.get(f"/download/{job_id}", headers=headers)
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "Output file not found"
    finally:
        _cleanup_job(app_module, job_id)

    # 成功：本地文件模式直接返回 ZIP 流
    job_id = _new_job_id("download-ok")
    output_dir = _completed_output(app_module, job_id)
    _create_job(app_module, job_id, user["id"], status="completed", progress=100,
                output_file=str(output_dir / "skills_output.zip"))
    try:
        resp = client.get(f"/download/{job_id}", headers=headers)
        assert resp.status_code == 200
        assert resp.data.startswith(b"PK")
        assert "application/zip" in resp.headers["Content-Type"]
    finally:
        _cleanup_job(app_module, job_id)


def test_local_download_contract(client, dev_login):
    """/api/local-download/<path>：401 未认证、403 越权、404 文件不存在、200 文件流。"""
    _token_a, user_a = dev_login()
    token_b, user_b = dev_login()
    job_id = _new_job_id("local")

    key = _local_storage_key(user_a["id"], job_id)
    try:
        assert client.get(f"/api/local-download/{key}").status_code == 401

        resp = client.get(f"/api/local-download/{key}", headers=_auth(token_b))
        assert resp.status_code == 403
        assert resp.get_json()["error"] == "You do not have access to this file"

        # 本用户路径但文件不存在
        missing = f"uploads/{user_b['id']}/{job_id}/missing.pdf"
        resp = client.get(f"/api/local-download/{missing}", headers=_auth(token_b))
        assert resp.status_code == 404
        assert "File not found" in resp.get_json()["error"]

        # 成功：本人文件
        resp = client.get(f"/api/local-download/{key}", headers=_auth(_token_a))
        assert resp.status_code == 200
        assert resp.data.startswith(b"PK")
    finally:
        _cleanup_local(user_a["id"], job_id)


def test_jobs_contract(client, app_module, dev_login):
    """/api/jobs（API.md 未收录）：401 未认证、200 返回只含本人任务的裸数组。"""
    assert client.get("/api/jobs").status_code == 401

    token, user = dev_login()
    job_id = _new_job_id("jobs")
    _create_job(app_module, job_id, user["id"], status="queued")
    try:
        resp = client.get("/api/jobs", headers=_auth(token))
        assert resp.status_code == 200
        payload = resp.get_json()
        assert isinstance(payload, list), "该接口返回裸数组，没有 success 包装"

        matched = [job for job in payload if job.get("job_id") == job_id]
        assert matched, "本人任务应出现在 /api/jobs"
        assert set(matched[0]) >= {"status", "filename", "progress"}
    finally:
        _cleanup_job(app_module, job_id)


def test_metadata_contract(client, app_module, dev_login):
    """/api/metadata/<job_id>：401 未认证、400 未完成、404 无元数据、200 四个字段。"""
    unknown = _new_job_id("meta-unknown")
    assert client.get(f"/api/metadata/{unknown}").status_code == 401

    token, user = dev_login()
    headers = _auth(token)

    job_id = _new_job_id("meta-active")
    _create_job(app_module, job_id, user["id"], status="processing")
    try:
        resp = client.get(f"/api/metadata/{job_id}", headers=headers)
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Processing not completed"
    finally:
        _cleanup_job(app_module, job_id)

    job_id = _new_job_id("meta-missing")
    output_dir = _completed_output(app_module, job_id, with_metadata=False)
    _create_job(app_module, job_id, user["id"], status="completed", progress=100,
                output_file=str(output_dir / "skills_output.zip"))
    try:
        resp = client.get(f"/api/metadata/{job_id}", headers=headers)
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "Metadata not found"
    finally:
        _cleanup_job(app_module, job_id)

    job_id = _new_job_id("meta-ok")
    output_dir = _completed_output(app_module, job_id)
    _create_job(app_module, job_id, user["id"], status="completed", progress=100,
                output_file=str(output_dir / "skills_output.zip"))
    try:
        resp = client.get(f"/api/metadata/{job_id}", headers=headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["source"] == "book.pdf"
        assert body["total_skills"] == 2
        assert body["language"] == "en"
        assert "generated_at" in body
    finally:
        _cleanup_job(app_module, job_id)


@pytest.mark.parametrize(
    "route", ["/download/{job_id}", "/api/metadata/{job_id}"]
)
def test_result_routes_unknown_job_returns_404(client, dev_login, route):
    """未知 job_id（无 DB 行、无 metadata、无产物）返回 404，与越权 403 区分。"""
    token, _user = dev_login()
    unknown = _new_job_id("unknown-result")

    resp = client.get(route.format(job_id=unknown), headers=_auth(token))

    assert resp.status_code == 404
    assert resp.get_json()["error"] == "Job not found"


def test_skill_contract(client, app_module, dev_login):
    """/api/skill/<job_id>/<skill_file>：401 未认证、400 非法路径、404 缺失、200 文本。"""
    job_id = _new_job_id("skill")
    assert client.get(f"/api/skill/{job_id}/SKILL.md").status_code == 401

    token, user = dev_login()
    headers = _auth(token)
    output_dir = _completed_output(app_module, job_id)
    skill_dir = output_dir / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("# nested skill\n", encoding="utf-8")
    _create_job(app_module, job_id, user["id"], status="completed", progress=100,
                output_file=str(output_dir / "skills_output.zip"))
    try:
        # 错误分支一：目录穿越（%2e%2e 会被 Flask 解码成 ..）
        resp = client.get(f"/api/skill/{job_id}/%2e%2e", headers=headers)
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Invalid skill file path"

        # 错误分支二：技能目录不存在
        resp = client.get(f"/api/skill/{job_id}/no-such-skill", headers=headers)
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "Skill file not found"

        # 成功：传技能目录名时自动读取其中的 SKILL.md
        resp = client.get(f"/api/skill/{job_id}/demo-skill", headers=headers)
        assert resp.status_code == 200
        assert "text/plain" in resp.headers["Content-Type"]
        assert "nested skill" in resp.get_data(as_text=True)
    finally:
        _cleanup_job(app_module, job_id)


def test_featured_skills_contract(client, app_module, dev_login):
    """GET /api/featured-skills：无需 token；已登录只取本人；limit 生效。"""
    # 未认证：公开接口返回空列表也是成功形态
    resp = client.get("/api/featured-skills")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert isinstance(body["skills"], list)

    token, user = dev_login()
    job_id = _new_job_id("featured")
    client_db = _insert_skill_row(
        app_module,
        user["id"],
        job_id,
        [
            {"skill_id": "s1", "name": "Skill One", "description": "d1"},
            {"skill_id": "s2", "name": "Skill Two", "description": "d2"},
            {"skill_id": "s3", "name": "Skill Three", "description": "d3"},
        ],
        pdf_name="featured.pdf",
    )
    try:
        resp = client.get("/api/featured-skills?limit=2", headers=_auth(token))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert len(body["skills"]) == 2, body
        for item in body["skills"]:
            assert set(item) == {"skill_id", "name", "description", "source"}
            assert item["source"] == "featured.pdf"
            assert item["skill_id"] in {"s1", "s2", "s3"}
    finally:
        client_db.table("user_skills").delete().eq("job_id", job_id).execute()


def test_featured_skills_invalid_limit_degrades(client):
    """非法 limit 不抛 500：当前实现降级为 200 + 空列表（API.md 未定义该分支）。"""
    resp = client.get("/api/featured-skills?limit=abc")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["skills"] == []
