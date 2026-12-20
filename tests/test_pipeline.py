"""上传 -> 状态轮询 -> 下载 的主链路用例。"""

import io
import time


def test_upload_status_download_roundtrip(client, dev_login, small_pdf):
    token, _user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}

    resp = client.post(
        "/api/upload",
        headers=headers,
        data={"file": (io.BytesIO(small_pdf), "skeleton.pdf"), "language": "en"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    payload = resp.get_json()
    job_id = payload["job_id"]
    assert payload["status"] == "queued"
    assert payload["remaining_tasks"] == 9

    status = None
    deadline = time.time() + 300
    while time.time() < deadline:
        resp = client.get(f"/api/status/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        status = resp.get_json()
        if status["status"] in ("completed", "failed", "stopped"):
            break
        time.sleep(0.5)

    assert status is not None, "任务未在超时时间内结束"
    assert status["status"] == "completed", status

    try:
        resp = client.get(f"/download/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.get_data(as_text=True)

        # 本地存储模式下返回 JSON + download_url，S3 模式下直接返回文件
        if "application/json" in resp.headers.get("Content-Type", ""):
            download_url = resp.get_json()["download_url"]
            assert download_url
            resp = client.get(download_url, headers=headers)
            assert resp.status_code == 200, resp.get_data(as_text=True)

        assert resp.data.startswith(b"PK"), "下载内容不是 ZIP"
    finally:
        client.delete(f"/api/delete/{job_id}", headers=headers)
