"""0 技能必须判失败（fix/fail-on-empty-skills）。

结论级覆盖：
- 无文本层 PDF：任务 failed + reason=no_text_layer，不产 zip / metadata，落一行
  user_skills（status=failed，带 failure_reason），不上传对象存储，预占配额归还；
- 有文本但生成阶段为 0：同上，reason=no_skills；
- 正常 PDF：仍 completed，zip 与 user_skills 行为不变。
"""

import io
import time
import uuid

import pytest


@pytest.fixture(autouse=True)
def _clean_quota_state(app_module):
    """预占登记表 + 落盘台账是模块级状态，用例间必须清空。"""
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
    app_module._QUOTA_LEDGER_FILE.unlink(missing_ok=True)
    yield
    with app_module._QUOTA_LOCK:
        app_module._quota_reservations.clear()
    app_module._QUOTA_LEDGER_FILE.unlink(missing_ok=True)


def _blank_pdf(pages=3):
    """只画空白页：模拟扫描版 / 无文本层 PDF（pdfplumber 提取不到任何文本）。"""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for _ in range(pages):
        c.showPage()
    c.save()
    return buf.getvalue()


def _upload(client, headers, pdf_bytes, filename):
    return client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(pdf_bytes), filename), "language": "en"},
        content_type="multipart/form-data",
    )


def _wait_terminal(client, job_id, headers, timeout=120):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        resp = client.get(f"/api/status/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        status = resp.get_json()
        if status["status"] in ("completed", "failed", "stopped"):
            return status
        time.sleep(0.05)
    raise AssertionError(f"任务未在 {timeout}s 内结束: {status}")


def _user_row(db_client, user_id):
    rows = db_client.table("users").select("*").eq("id", user_id).execute().data
    assert len(rows) == 1
    return rows[0]


def _skill_rows(db_client, job_id):
    return db_client.table("user_skills").select("*").eq("job_id", job_id).execute().data


def _wait_skill_row(db_client, job_id, timeout=10):
    """终态发布与落库之间有毫秒级窗口，轮询到行出现（或超时返回空）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = _skill_rows(db_client, job_id)
        if rows:
            return rows
        time.sleep(0.02)
    return []


def _wait_user_settled(db_client, user_id, timeout=5):
    """成功路径先发布 completed、之后才 `_commit_quota`：计次晚几毫秒落库。
    与 `_wait_skill_row` 同一手法，等到 total_tasks_used 落库或超时返回最后一行
    （CI run 50614066852 就是抢在结算前读到 total_tasks_used=0）。
    """
    deadline = time.time() + timeout
    row = _user_row(db_client, user_id)
    while time.time() < deadline and row["total_tasks_used"] != 1:
        time.sleep(0.02)
        row = _user_row(db_client, user_id)
    return row


@pytest.fixture
def upload_spy(app_module, monkeypatch):
    """记录 upload_job_outputs 是否被调用（0 技能时不应触发任何对象存储上传）。"""
    calls = []
    real = app_module.upload_job_outputs

    def _spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(app_module, "upload_job_outputs", _spy)
    return calls


def test_no_text_pdf_fails_without_artifacts(
    client, app_module, dev_login, db_client, upload_spy
):
    """无文本层 PDF：failed + no_text_layer，且不留 zip/记录/扣费。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    resp = _upload(client, headers, _blank_pdf(), "scanned.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    job_id = body["job_id"]
    assert body["remaining_tasks"] == 9, "上传时应先预占一次配额"

    try:
        status = _wait_terminal(client, job_id, headers)

        assert status["status"] == "failed", status
        assert status["reason"] == app_module.EMPTY_SKILLS_REASON_NO_TEXT
        assert status["error"] == app_module.EMPTY_SKILLS_MESSAGES[
            app_module.EMPTY_SKILLS_REASON_NO_TEXT
        ]
        assert "download_url" not in status

        # 不打包、不上传对象存储；但必须落一行 failed（阶段 3 P0），列表可见
        output_dir = app_module.OUTPUT_FOLDER / job_id
        assert not (output_dir / "skills_output.zip").exists()
        assert not (output_dir / "metadata.json").exists()
        rows = _wait_skill_row(db_client, job_id)
        assert len(rows) == 1, "失败任务必须落一行 user_skills"
        assert rows[0]["status"] == "failed"
        assert rows[0]["skills_data"]["failure_reason"] == (
            app_module.EMPTY_SKILLS_REASON_NO_TEXT
        )
        assert upload_spy == []

        # 下载入口拒绝已失败任务
        download = client.get(f"/download/{job_id}", headers=headers)
        assert download.status_code == 400

        # 配额归还：余额回到 10，未累加已用次数，预占已出表
        row = _user_row(db_client, user["id"])
        assert row["remaining_tasks"] == 10
        assert row["total_tasks_used"] == 0
        assert job_id not in app_module._quota_reservations
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_text_pdf_with_zero_skills_fails(
    client, app_module, dev_login, small_pdf, db_client, upload_spy, monkeypatch
):
    """有文本但生成 0 技能：同样 failed，且 save_results/打包/上传都没发生。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    class _EmptyPipeline:
        def __init__(self, *args, **kwargs):
            self.output_dir = None

        def run(self):
            # 切出了章节，但生成阶段没有任何技能
            return {
                "stages": {
                    "extract": {"chapters": 3},
                    "density": {"analyzed": 3, "avg_density": 0.5},
                    "fusion": {"groups": 0},
                    "generation": {"skills": 0},
                },
                "skills": [],
            }

        def save_results(self, results):
            raise AssertionError("0 技能不应落盘")

    def _create_zip(*args, **kwargs):
        raise AssertionError("0 技能不应生成 zip")

    monkeypatch.setattr(app_module, "PDF2SkillsPipeline", _EmptyPipeline)
    monkeypatch.setattr(app_module, "create_zip", _create_zip)

    resp = _upload(client, headers, small_pdf, "no-skills.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        status = _wait_terminal(client, job_id, headers)

        assert status["status"] == "failed", status
        assert status["reason"] == app_module.EMPTY_SKILLS_REASON_NO_SKILLS
        assert status["error"] == app_module.EMPTY_SKILLS_MESSAGES[
            app_module.EMPTY_SKILLS_REASON_NO_SKILLS
        ]

        assert not (app_module.OUTPUT_FOLDER / job_id / "skills_output.zip").exists()
        rows = _wait_skill_row(db_client, job_id)
        assert len(rows) == 1, "失败任务必须落一行 user_skills"
        assert rows[0]["status"] == "failed"
        assert rows[0]["skills_data"]["failure_reason"] == (
            app_module.EMPTY_SKILLS_REASON_NO_SKILLS
        )
        assert upload_spy == []

        row = _user_row(db_client, user["id"])
        assert row["remaining_tasks"] == 10
        assert row["total_tasks_used"] == 0
        assert job_id not in app_module._quota_reservations
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_empty_skills_reason_mapping(app_module):
    """extract 阶段的归因进白名单才透传；未知原因退回保守口径。"""
    classify = app_module._empty_skills_failure

    for reason in (
        app_module.EMPTY_SKILLS_REASON_NO_TEXT,
        app_module.EMPTY_SKILLS_REASON_GARBLED,
        app_module.EMPTY_SKILLS_REASON_UNSTRUCTURED,
    ):
        got_reason, message = classify(
            {"stages": {"extract": {"chapters": 0, "reason": reason}}}
        )
        assert got_reason == reason
        assert message == app_module.EMPTY_SKILLS_MESSAGES[reason]

    # 未知/缺失 reason：老结果或解析异常，按章节数兜底
    got_reason, _ = classify({"stages": {"extract": {"chapters": 0, "reason": "bogus"}}})
    assert got_reason == app_module.EMPTY_SKILLS_REASON_NO_CONTENT
    got_reason, _ = classify({"stages": {"extract": {"chapters": 4}}})
    assert got_reason == app_module.EMPTY_SKILLS_REASON_NO_SKILLS


def test_normal_pdf_still_completes(client, dev_login, small_pdf, db_client):
    """正常 PDF：行为不变——completed + 有 zip + user_skills + 计次。"""
    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    resp = _upload(client, headers, small_pdf, f"normal-{uuid.uuid4().hex}.pdf")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    job_id = resp.get_json()["job_id"]

    try:
        status = _wait_terminal(client, job_id, headers, timeout=300)

        assert status["status"] == "completed", status
        assert status.get("download_url")
        assert "reason" not in status

        download = client.get(f"/download/{job_id}", headers=headers)
        assert download.status_code == 200, download.get_data(as_text=True)
        if "application/json" in download.headers.get("Content-Type", ""):
            follow = client.get(download.get_json()["download_url"], headers=headers)
            assert follow.status_code == 200, follow.get_data(as_text=True)
            download = follow
        assert download.data.startswith(b"PK"), "下载内容不是 ZIP"

        rows = _skill_rows(db_client, job_id)
        assert len(rows) == 1
        assert rows[0]["skills_count"] >= 1

        row = _wait_user_settled(db_client, user["id"])
        assert row["remaining_tasks"] == 9
        assert row["total_tasks_used"] == 1
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)


def test_completed_terminal_settles_usage_after_wait(
    client, app_module, dev_login, small_pdf, db_client, monkeypatch
):
    """终态先可见、计次后落库：把计次放慢后，等待仍必须结算为 1（回归 50614066852）。"""
    real_record = app_module._record_task_used

    def _slow_record(client_, user_id):
        time.sleep(0.4)  # 生产窗口 = 一次台账 fsync + 一次条件更新，这里放大到必现
        return real_record(client_, user_id)

    monkeypatch.setattr(app_module, "_record_task_used", _slow_record)

    token, user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    resp = _upload(client, headers, small_pdf, "race-settle.pdf")
    job_id = resp.get_json()["job_id"]

    try:
        status = _wait_terminal(client, job_id, headers, timeout=120)
        assert status["status"] == "completed", status
        row = _wait_user_settled(db_client, user["id"])
        assert row["total_tasks_used"] == 1, "终态已可见，但配额始终没计次"
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)
