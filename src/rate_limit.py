"""发送验证码接口的单进程内存频控（审计项 R19）。

只服务于 `/api/auth/send-code`，提供三层保护：

- 同号冷却：同一手机号在 `SEND_CODE_COOLDOWN_SECONDS` 内重复请求直接拒绝；
- 单号窗口上限：`SEND_CODE_WINDOW_SECONDS` 内最多 `SEND_CODE_PHONE_LIMIT` 次；
- 单 IP 窗口上限：同一窗口内最多 `SEND_CODE_IP_LIMIT` 次。

计数只存在当前进程内存里，多 worker 不共享，进程重启即清零。
调用方必须在真正触发短信发送之前调用 `check_send_code`。
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from typing import Deque, Dict, Optional, Tuple


def _env_positive_int(name: str, default: int) -> int:
    """读取正整数环境变量，非法或非正数回退默认值。"""
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# 默认值：同号 60 秒冷却；单号每小时 5 次；单 IP 每小时 20 次
COOLDOWN_SECONDS = _env_positive_int("SEND_CODE_COOLDOWN_SECONDS", 60)
PHONE_LIMIT = _env_positive_int("SEND_CODE_PHONE_LIMIT", 5)
IP_LIMIT = _env_positive_int("SEND_CODE_IP_LIMIT", 20)
WINDOW_SECONDS = _env_positive_int("SEND_CODE_WINDOW_SECONDS", 3600)

# 429 响应里 error 文案；键为拒绝原因
MESSAGES = {
    "cooldown": "Verification code already sent. Please wait before requesting again.",
    "phone_limit": "Too many verification code requests for this phone number.",
    "ip_limit": "Too many verification code requests from this IP address.",
}

_lock = threading.Lock()
_phone_hits: Dict[str, Deque[float]] = {}
_ip_hits: Dict[str, Deque[float]] = {}


def _prune(hits: Deque[float], now: float) -> None:
    """丢弃窗口之外的命中记录。"""
    while hits and now - hits[0] >= WINDOW_SECONDS:
        hits.popleft()


def _retry_after(now: float, since: float) -> int:
    """距离可再次发送还有多少秒（向上取整，至少 1 秒）。"""
    return max(1, math.ceil(WINDOW_SECONDS - (now - since)))


def reset_rate_limits() -> None:
    """清空全部计数；仅供测试 fixture 与运维重置使用。"""
    with _lock:
        _phone_hits.clear()
        _ip_hits.clear()


def check_send_code(phone: str, ip: str) -> Optional[Tuple[str, int]]:
    """校验是否允许发送验证码。

    Args:
        phone: 归一化后的手机号（如 `+8613800138000`）
        ip: 请求来源 IP

    Returns:
        None 表示放行并已计入本次请求；否则返回 `(原因, retry_after 秒)`，
        此时不会计入本次请求。
    """
    now = time.monotonic()
    with _lock:
        phone_hits = _phone_hits.setdefault(phone, deque())
        _prune(phone_hits, now)

        if phone_hits and now - phone_hits[-1] < COOLDOWN_SECONDS:
            return "cooldown", max(1, math.ceil(COOLDOWN_SECONDS - (now - phone_hits[-1])))

        if len(phone_hits) >= PHONE_LIMIT:
            return "phone_limit", _retry_after(now, phone_hits[0])

        ip_hits = _ip_hits.setdefault(ip, deque())
        _prune(ip_hits, now)

        if len(ip_hits) >= IP_LIMIT:
            return "ip_limit", _retry_after(now, ip_hits[0])

        phone_hits.append(now)
        ip_hits.append(now)
        return None
