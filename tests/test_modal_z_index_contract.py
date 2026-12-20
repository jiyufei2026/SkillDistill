"""弹窗层级契约（登录时「验证码已发送」被登录弹窗压住的回归）。

`templates/index.html` 是无构建的原生 SPA，仓库没有 JS 运行环境，沿用
`tests/test_frontend_init_contract.py` 的文本断言方式：直接解析 CSS 里各弹窗类的
z-index 数值，钉住三层顺序（自下而上）：

- `.auth-modal`（登录弹窗）
- `.success-modal` / `.error-modal` / `.confirm-modal`（提示弹窗，必须在登录弹窗之上）
- `.progress-modal`（上传进度，保持在提示弹窗之上，不能被盖住）
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")

TOAST_MODALS = ("success-modal", "error-modal", "confirm-modal")


def _z_index(class_name):
    """取某个弹窗类基础规则里的 z-index（跳过 -backdrop / -container 等派生规则）。"""
    rule = re.search(rf"\.{class_name}\s*\{{([^}}]*)\}}", INDEX_HTML)
    assert rule, f"找不到 .{class_name} 的 CSS 规则"
    value = re.search(r"z-index:\s*(-?\d+)", rule.group(1))
    assert value, f".{class_name} 规则里没有 z-index"
    return int(value.group(1))


def test_toast_modals_stack_above_auth_modal():
    """提示弹窗必须高于登录弹窗：登录时「验证码已发送」的按钮要点得到。"""
    auth = _z_index("auth-modal")
    for name in TOAST_MODALS:
        assert _z_index(name) > auth, f".{name} 层级必须高于登录弹窗（{auth}）"


def test_progress_modal_stays_above_toast_modals():
    """进度弹窗仍是提示弹窗之上的临时层，修提示层级时不能把它压下去。"""
    toast_top = max(_z_index(name) for name in TOAST_MODALS)
    assert _z_index("progress-modal") > toast_top, "进度弹窗不能被提示弹窗盖住"
