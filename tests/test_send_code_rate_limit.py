"""send-code 频控（R19）：冷却、单号/单 IP 窗口上限与发送前置校验。"""


def _send_code(client, phone):
    return client.post("/api/auth/send-code", json={"phone": phone})


def test_same_phone_cooldown_returns_429(client, phone_factory):
    """同一手机号 60 秒内重复请求返回 429，并带 Retry-After。"""
    phone = phone_factory()

    assert _send_code(client, phone).status_code == 200

    resp = _send_code(client, phone)

    assert resp.status_code == 429
    body = resp.get_json()
    assert body["error"] == "Verification code already sent. Please wait before requesting again."
    assert body["retry_after"] == 60
    assert resp.headers["Retry-After"] == "60"


def test_phone_hourly_limit(client, phone_factory, monkeypatch):
    """单号窗口内第 6 次请求被拒（测试中把冷却调为 0 以触达窗口上限）。"""
    import rate_limit

    monkeypatch.setattr(rate_limit, "COOLDOWN_SECONDS", 0)
    phone = phone_factory()

    for _ in range(rate_limit.PHONE_LIMIT):
        assert _send_code(client, phone).status_code == 200

    resp = _send_code(client, phone)

    assert resp.status_code == 429
    body = resp.get_json()
    assert body["error"] == "Too many verification code requests for this phone number."
    assert 1 <= body["retry_after"] <= rate_limit.WINDOW_SECONDS
    assert resp.headers["Retry-After"] == str(body["retry_after"])


def test_ip_hourly_limit(client, phone_factory):
    """同一 IP 窗口内超过上限的请求被拒，即使手机号各不相同。"""
    import rate_limit

    phones = [phone_factory() for _ in range(rate_limit.IP_LIMIT)]
    for phone in phones:
        assert _send_code(client, phone).status_code == 200

    resp = _send_code(client, phone_factory())

    assert resp.status_code == 429
    body = resp.get_json()
    assert body["error"] == "Too many verification code requests from this IP address."
    assert 1 <= body["retry_after"] <= rate_limit.WINDOW_SECONDS


def test_different_phones_do_not_share_cooldown(client, phone_factory):
    """一个号码进入冷却不影响另一个号码。"""
    first, second = phone_factory(), phone_factory()

    assert _send_code(client, first).status_code == 200
    assert _send_code(client, first).status_code == 429
    assert _send_code(client, second).status_code == 200


def test_reset_rate_limits_restores_sending(client, phone_factory, app_module):
    """调用 reset_rate_limits() 后同号可立即再次发送。"""
    phone = phone_factory()

    assert _send_code(client, phone).status_code == 200
    assert _send_code(client, phone).status_code == 429

    app_module.reset_rate_limits()

    assert _send_code(client, phone).status_code == 200


def test_rate_limited_request_does_not_send_sms(
    client, app_module, phone_factory, app_env, monkeypatch
):
    """429 请求必须在调用短信发送之前返回，发送函数不被调用。"""
    app_env(DEV_MODE="false")
    monkeypatch.setattr(app_module, "ALIYUN_ACCESS_KEY_ID", "test-key")
    monkeypatch.setattr(app_module, "ALIYUN_ACCESS_KEY_SECRET", "test-secret")
    monkeypatch.setattr(app_module, "ALIYUN_SMS_SIGN_NAME", "test-sign")
    monkeypatch.setattr(app_module, "ALIYUN_SMS_TEMPLATE_CODE", "test-template")

    sent = []

    def fake_send(phone, code):
        sent.append((phone, code))
        return {"success": True, "request_id": "stub"}

    monkeypatch.setattr(app_module, "send_aliyun_sms", fake_send)

    phone = phone_factory()

    assert _send_code(client, phone).status_code == 200
    assert len(sent) == 1

    resp = _send_code(client, phone)

    assert resp.status_code == 429
    assert len(sent) == 1
