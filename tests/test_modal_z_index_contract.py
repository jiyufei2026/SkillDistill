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

# 去掉注释再切规则：CSS 注释里也出现过 `.auth-modal` 字样，留着会被误当成选择器
STYLE_CSS = re.sub(
    r"/\*.*?\*/",
    "",
    "".join(re.findall(r"<style>(.*?)</style>", INDEX_HTML, re.S)),
    flags=re.S,
)
CSS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def _auth_modal_z_index_declarations():
    r"""列出所有给 `.auth-modal` 声明 z-index 的规则（选择器, 取值）。

    选择器按 `(?![\w-])` 卡住，只认 `.auth-modal` 与它的复合选择器
    （如 `.auth-modal.active`），排除 `.auth-modal-backdrop` 这类派生元素。
    """
    found = []
    for selector, body in CSS_RULE.findall(STYLE_CSS):
        parts = [part.strip() for part in selector.split(",")]
        if not any(re.match(r"\.auth-modal(?![\w-])", part) for part in parts):
            continue
        value = re.search(r"z-index:\s*(-?\d+)", body)
        if value:
            found.append((selector.strip(), int(value.group(1))))
    return found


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


def test_auth_modal_z_index_declared_once():
    """`.auth-modal` 的 z-index 只能声明一处，取值必须唯一。

    `_z_index` 只读第一条匹配到的规则；若后面再补一条更高特异性的规则
    （例如 `.auth-modal.active { z-index: 20000 }`），测试仍读旧值保持绿，
    浏览器却按层叠顺序用新值，登录时「验证码已发送」被压住的问题会原样复现。
    所以这里不计较具体数值，只钉住「不许出现第二个声明」。
    """
    declarations = _auth_modal_z_index_declarations()
    assert len(declarations) == 1, (
        f".auth-modal 的 z-index 只允许声明一处，实际 {len(declarations)} 处：{declarations}"
        "；多一处就能用更高特异性规则绕过上面的层级契约"
    )

