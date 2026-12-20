#!/usr/bin/env python3
"""
SkillDistill 最小冒烟测试（离线本地模式）

前置条件：
  1. 服务已启动，且使用离线配置（DEV_MODE 默认已为 false，必须显式打开）：
       USE_LOCAL_DB=true USE_LOCAL_STORAGE=true LOCAL_DATA_DIR=<可写目录> DEV_MODE=true
  2. 依赖已安装（requirements.txt，含 requests / reportlab）

运行：
  SMOKE_BASE_URL=http://127.0.0.1:5000 python3 tests/smoke_test.py

覆盖路径：首页 200 -> DEV 模式登录 -> 上传小 PDF -> 任务状态轮询 -> 下载 ZIP
每次运行使用随机手机号，避免任务配额耗尽，可在同一服务上重复执行。
"""

import io
import os
import random
import time
import unittest

import requests
from reportlab.pdfgen import canvas

BASE_URL = os.getenv("SMOKE_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
JOB_TIMEOUT = int(os.getenv("SMOKE_JOB_TIMEOUT", "180"))


def _random_phone() -> str:
    """生成 11 位、以 1 开头的手机号，保证每次运行的用户不重复。"""
    return "1" + "".join(random.choice("0123456789") for _ in range(10))


def _make_pdf_bytes() -> bytes:
    """生成一个含真实章节结构的小 PDF，避免依赖外部样例文件。

    只有标题 + 一行正文的 PDF 会被章节检测丢弃，最终 0 技能判失败；
    冒烟用例要断言「转换成功」，样本必须能真正切出章节。
    """
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 760, "Chapter 1: Smoke Test Chapter")
    y = 730
    for i in range(1, 19):
        c.drawString(
            72, y, f"Paragraph {i}: This paragraph exists only to exercise the upload pipeline."
        )
        y -= 16
    c.showPage()
    c.save()
    return buf.getvalue()


class SmokeTest(unittest.TestCase):
    token = None
    user = None
    job_id = None

    @classmethod
    def setUpClass(cls):
        cls.phone = _random_phone()
        resp = requests.post(
            f"{BASE_URL}/api/auth/send-code",
            json={"phone": cls.phone},
            timeout=30,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body.get("dev_mode") is True, (
            f"服务未以 DEV_MODE=true 启动（DEV_MODE 默认已改为 false）: {body}"
        )
        assert body.get("dev_code") == "123456", body

        resp = requests.post(
            f"{BASE_URL}/api/auth/verify-code",
            json={"phone": cls.phone, "token": "123456"},
            timeout=30,
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        cls.token = payload["token"]
        cls.user = payload["user"]

    @classmethod
    def tearDownClass(cls):
        # 清理本次任务，避免重复运行时本地存储不断累积
        if cls.job_id:
            try:
                requests.delete(
                    f"{BASE_URL}/api/delete/{cls.job_id}",
                    headers={"Authorization": f"Bearer {cls.token}"},
                    timeout=60,
                )
            except Exception:
                pass

    def test_01_homepage(self):
        resp = requests.get(f"{BASE_URL}/", timeout=30)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("SkillDistill", resp.text)

    def test_02_dev_login(self):
        self.assertTrue(self.token)
        self.assertEqual(self.user["phone"], "+86" + self.phone)
        self.assertEqual(self.user["remaining_tasks"], 10)

        resp = requests.get(
            f"{BASE_URL}/api/user/status",
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=30,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])

    def test_03_upload_status_download(self):
        files = {"file": ("smoke.pdf", _make_pdf_bytes(), "application/pdf")}
        resp = requests.post(
            f"{BASE_URL}/api/upload",
            headers={"Authorization": f"Bearer {self.token}"},
            files=files,
            data={"language": "en"},
            timeout=60,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        cls_job_id = resp.json()["job_id"]
        type(self).job_id = cls_job_id
        # 新语义：配额在上传时预占，所以这里已经是 9（初始 10）；
        # 任务失败 / 停止 / 删除会归还，成功才累加 total_tasks_used。
        self.assertEqual(resp.json()["remaining_tasks"], 9)

        deadline = time.time() + JOB_TIMEOUT
        status = None
        while time.time() < deadline:
            resp = requests.get(
                f"{BASE_URL}/api/status/{cls_job_id}",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=30,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            status = resp.json()
            if status["status"] in ("completed", "failed", "stopped"):
                break
            time.sleep(2)

        self.assertIsNotNone(status)
        self.assertEqual(status["status"], "completed", status)

        resp = requests.get(
            f"{BASE_URL}/download/{cls_job_id}",
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=60,
        )
        self.assertEqual(resp.status_code, 200, resp.text)

        if "application/json" in resp.headers.get("Content-Type", ""):
            download_url = resp.json()["download_url"]
            self.assertTrue(download_url)
            resp = requests.get(
                f"{BASE_URL}{download_url}",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=60,
            )
            self.assertEqual(resp.status_code, 200, resp.text)

        self.assertTrue(resp.content.startswith(b"PK"), "下载内容不是 ZIP")


if __name__ == "__main__":
    unittest.main(verbosity=2)
