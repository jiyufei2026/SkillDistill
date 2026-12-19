"""首屏初始化契约（三处存量前端 bug 的回归钉子）。

仓库没有 JS 运行环境，只能对 `templates/index.html` 做文本断言，钉住三处：

- `startStatusPolling` 必须先有定义再被调用：首屏恢复「处理中」任务全靠它，
  未定义时 `loadData` 里抛 ReferenceError，被 catch 吞掉后轮询永不启动；
- `statusCheckIntervals` 必须用可变声明的 `let`：`clearAllStatusChecks()` 会整体
  重新赋值成 `{}`，声明成 `const` 时每次离开「藏金」页都抛 TypeError；
- `switchPage` 切到「藏金」前必须等首屏 `loadData()` 落地，否则会拿着空列表判定
  「没有处理中任务」。
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")


def _js_function(name):
    """按顶层缩进切出一个函数的源码（到下一个顶层 function 声明为止）。"""
    start = INDEX_HTML.index(f"function {name}(")
    end = INDEX_HTML.find("\n        function ", start + 1)
    return INDEX_HTML[start:end if end != -1 else len(INDEX_HTML)]


def test_start_status_polling_is_defined_before_use():
    """轮询入口有定义（函数声明会提升，调用点在源码里可以更早），且接到卡片进度模式上。"""
    assert "function startStatusPolling(" in INDEX_HTML, "startStatusPolling 必须定义"
    body = _js_function("startStatusPolling")
    assert "checkStatusForBook(jobId)" in body, "startStatusPolling 必须复用 checkStatusForBook"
    assert "startStatusPolling(book.jobId)" in INDEX_HTML, "loadData 仍需为处理中任务启动轮询"


def test_status_check_intervals_is_reassignable():
    """clearAllStatusChecks 的 statusCheckIntervals = {} 需要 let 声明。"""
    assert "const statusCheckIntervals" not in INDEX_HTML, (
        "statusCheckIntervals 不能声明成 const，clearAllStatusChecks 会重复赋值"
    )
    assert "let statusCheckIntervals = {}" in INDEX_HTML


def test_switch_page_waits_for_initial_load_data():
    """切「藏金」前等首屏数据，避免读到空 myBooks。"""
    body = _js_function("switchPage")
    assert "await dataReadyPromise" in body, "switchPage 切藏金前必须等首屏数据"
    assert body.index("await dataReadyPromise") < body.index("checkProcessingBooks()"), (
        "必须先等数据落地再检查处理中任务"
    )
    assert "dataReadyPromise = loadData()" in INDEX_HTML, (
        "DOMContentLoaded 里要把 loadData 的 Promise 记到 dataReadyPromise"
    )
