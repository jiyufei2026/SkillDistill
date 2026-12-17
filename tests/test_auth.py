"""认证链路的行为固定用例（characterization）：保持当前实现可回归。"""


def test_dev_login_creates_user_with_initial_quota(client, dev_login):
    """DEV 模式下固定验证码 123456 可登录，新用户初始配额为 10。"""
    token, user = dev_login()

    assert token.startswith("dev_token_")
    assert user["phone"].startswith("+86")
    assert user["remaining_tasks"] == 10
    assert user["total_tasks_used"] == 0

    resp = client.get("/api/user/status", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["user"]["id"] == user["id"]


def test_wrong_verification_code_rejected(client, phone_factory):
    """DEV 模式下非 123456 的验证码必须被拒绝。"""
    phone = phone_factory()
    resp = client.post("/api/auth/send-code", json={"phone": phone})
    assert resp.status_code == 200
    assert resp.get_json()["dev_mode"] is True

    resp = client.post("/api/auth/verify-code", json={"phone": phone, "token": "000000"})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "INVALID_TOKEN"


def test_send_code_requires_phone(client):
    """缺少手机号时返回 400。"""
    resp = client.post("/api/auth/send-code", json={})
    assert resp.status_code == 400


def test_user_status_requires_token(client):
    """未带 token 查询用户状态返回 400。"""
    resp = client.get("/api/user/status")
    assert resp.status_code == 400
