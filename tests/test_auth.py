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


def test_dev_token_accepted_in_dev_mode(client, app_env):
    """DEV 模式下，带合法手机号后缀的 dev token 可正常使用。"""
    app_env(DEV_MODE="true")

    resp = client.get(
        "/api/user/status",
        headers={"Authorization": "Bearer dev_token_dev_user__8613800138002"},
    )

    assert resp.status_code == 200
    assert resp.get_json()["user"]["phone"] == "+8613800138002"


def test_dev_token_with_empty_suffix_rejected(client, app_env):
    """DEV 模式下，空后缀的 dev_token_ 也必须拒绝。"""
    app_env(DEV_MODE="true")

    resp = client.get("/api/user/status", headers={"Authorization": "Bearer dev_token_"})

    assert resp.status_code == 401


def test_dev_token_with_invalid_phone_suffix_rejected(client, app_env):
    """DEV 模式下，后缀不是 11 位手机号时拒绝。"""
    app_env(DEV_MODE="true")

    resp = client.get(
        "/api/user/status",
        headers={"Authorization": "Bearer dev_token_dev_user__not-a-phone"},
    )

    assert resp.status_code == 401


def test_dev_token_rejected_when_not_dev_mode(client, app_env):
    """非 DEV 模式下，即使后缀合法也不接受 dev token。"""
    app_env(DEV_MODE="false")

    resp = client.get(
        "/api/user/status",
        headers={"Authorization": "Bearer dev_token_dev_user__8613800138002"},
    )

    assert resp.status_code == 401


def test_admin_requires_exact_phone_match(app_module, app_env):
    """管理员必须与 ADMIN_PHONES 中的完整手机号精确匹配，不允许尾号命中。"""
    app_env(ADMIN_PHONES="13800138000,13900139000")

    assert app_module.is_admin({"phone": "+8613800138000"}) is True
    assert app_module.is_admin({"phone": "13800138000"}) is True
    assert app_module.is_admin({"phone": "+8613900139000"}) is True
    # 尾号相同但号码不同（旧实现的前缀/后缀匹配会误判）
    assert app_module.is_admin({"phone": "+86138001380001"}) is False
    assert app_module.is_admin({"phone": "+8613700137000"}) is False


def test_no_admin_when_admin_phones_unconfigured(app_module, app_env):
    """未配置 ADMIN_PHONES 时没有任何管理员。"""
    app_env(ADMIN_PHONES="")

    assert app_module.ADMIN_PHONES == set()
    assert app_module.is_admin({"phone": "+8613800138000"}) is False
    assert app_module.is_admin({"phone": ""}) is False
    assert app_module.is_admin(None) is False
