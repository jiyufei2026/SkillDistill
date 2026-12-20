"""上传「在途单例」与「唯一上传实现」契约。

仓库没有 JS 运行环境，只能对 `templates/index.html` 做文本契约断言，钉住四件事：

- 上传实现只有 `handleFileUpload` 一份：定义数必须为 1，再复制一条上传路径会立刻
  让等式不成立；
- 它在途期间有守卫：模块级 `uploadInFlight` 置位后，重复触发直接返回，不再发第二个
  请求，也不弹窗、不动进度弹窗；
- 守卫在函数开头生效（早于 XHR 创建），并且在 `finally` 里释放——一次失败或超时
  不能把上传入口永久锁死；
- 拖拽与文件选择两个入口调的是同一个函数，`new XMLHttpRequest()` 全文件只有一处。
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")

UPLOAD_FUNCTION = "handleFileUpload"
UPLOAD_ENTRIES = ("drop", "change")

# 顶层函数声明的起点：8 空格缩进（含 async）。用它切函数体，避免把下一个函数的
# 正文并进来——上传入口后面紧跟的就是 `async function handleFileUpload`。
TOP_LEVEL_FUNCTION = re.compile(r"\n {8}(?:async )?function ")


def _js_function(name):
    """按顶层缩进切出一个函数的源码（到下一个顶层 function 声明为止）。"""
    start = INDEX_HTML.index(f"function {name}(")
    match = TOP_LEVEL_FUNCTION.search(INDEX_HTML, start + 1)
    return INDEX_HTML[start:match.start() if match else len(INDEX_HTML)]


def test_upload_implementation_is_unique():
    """上传只有 handleFileUpload 一份，且仍是 async（守卫的裸 return 才自带 Promise）。"""
    assert INDEX_HTML.count(f"function {UPLOAD_FUNCTION}(") == 1, (
        "上传实现只能有一份；出现第二份说明又分叉了一条上传路径"
    )
    assert INDEX_HTML.count(f"async function {UPLOAD_FUNCTION}(") == 1, (
        "上传入口必须保持 async：两个事件入口直接对它 .catch()，守卫提前 return 时"
        "也得返回 Promise，否则拖拽尾巴会抛 TypeError"
    )


def test_in_flight_flag_is_single_module_level_declaration():
    """在途标志是模块级 let，全文件只有一份声明，两个入口共用同一份。"""
    assert INDEX_HTML.count("let uploadInFlight = false;") == 1, (
        "在途标志要在模块级声明一次；声明两份等于各判各的，守卫失效"
    )
    assert "\n        let uploadInFlight = false;" in INDEX_HTML, (
        "标志必须是模块级（8 空格缩进）声明，不能缩进进某个函数里"
    )
    assert "let uploadInFlight" not in _js_function(UPLOAD_FUNCTION), (
        "函数内不能重新声明局部标志，否则每次调用都是新的一份"
    )


def test_upload_guard_short_circuits_before_xhr():
    """重复触发在函数开头就被挡掉：不弹窗、不动进度弹窗、不发第二个请求。"""
    body = _js_function(UPLOAD_FUNCTION)
    assert "if (uploadInFlight)" in body, "handleFileUpload 缺在途守卫"
    assert body.index("if (uploadInFlight)") < body.index("console.log('=== 开始上传文件"), (
        "守卫必须是函数开头第一段逻辑，不能等日志都打完再判"
    )

    marker = body.index("if (uploadInFlight)")
    branch = body[marker:body.index("console.log('=== 开始上传文件", marker)]
    assert "console.warn" in branch, "重复触发要留痕，不能完全静默"
    assert "return;" in branch, "重复触发直接返回，不能再走一遍校验与上传"
    for forbidden in ("showAlert", "progressModal", "uploadInFlight = false"):
        assert forbidden not in branch, (
            f"守卫分支不许出现 {forbidden}：重复触发既不弹窗，也不替在途那次释放标志"
        )

    assert "uploadInFlight = true;" in body, "校验通过后必须置位"
    assert body.index("uploadInFlight = true;") > marker, "置位只能在守卫之后"


def test_upload_flag_released_in_finally():
    """标志只在 finally 里释放一次，且挂在真正那一次上传任务上。"""
    body = _js_function(UPLOAD_FUNCTION)
    assert body.count("uploadInFlight = true;") == 1, "置位点只能有一处"
    assert body.count("uploadInFlight = false") == 1, "释放点只能有一处，避免互相抵消"

    marker = body.index("uploadInFlight = false")
    assert "finally(" in body[:marker], "释放必须挂在 finally 上，失败和超时也要走到"
    assert "return uploadTask.finally(" in body, "finally 要挂在返回给调用方的那个 Promise 上"
    assert body.index("xhr.send(formData)") < marker, "释放点必须在请求发出之后"


def test_both_entries_share_one_upload_function():
    """拖拽与文件选择都调 handleFileUpload，XHR 也只有一处。"""
    setup = _js_function("setupDragAndDrop")
    for event in UPLOAD_ENTRIES:
        assert f"addEventListener('{event}'" in setup, f"{event} 入口不能丢"
    assert setup.count(f"{UPLOAD_FUNCTION}(") == 2, (
        "拖拽与文件选择两个事件入口都必须调 handleFileUpload，各算一次"
    )

    assert INDEX_HTML.count(f"{UPLOAD_FUNCTION}(") == 3, (
        "全文件应为 1 处定义 + 2 处入口调用；第三处调用说明绕过了在途守卫"
    )
    assert INDEX_HTML.count("new XMLHttpRequest()") == 1, "XHR 只能有一处，多一处就是并行上传"
    assert "new XMLHttpRequest()" in _js_function(UPLOAD_FUNCTION), "XHR 必须留在上传实现里"
