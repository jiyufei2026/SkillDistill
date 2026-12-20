"""停炉轮询契约（PR #23 评审遗留四条的前端断言）。

仓库没有 JS 运行环境，只能对 `templates/index.html` 做文本契约断言，钉住四处：

- 每套仍在使用的轮询（pollJob 单例 + 尚未迁移的旧实现）都认
  `status.status === 'stopped'`，清定时器、把卡片刷成 stopped，且不弹成功/失败弹窗；
- 停炉成功提示用「已停炉」标题，不走 showAlert 的默认标题「铸成」；
- 终态卡片不再渲染「N 个技能」，避免 0 被读成「生成失败」；
- 停止确认文案不再承诺不存在的「重新开始」入口。
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")

# 轮询函数：函数名 -> 该函数体内「更新书籍状态」用的局部变量名
# 弹窗版（checkStatusForBookWithModal）已合并进 pollJob，这里只剩尚未迁移的两套
POLLERS = {
    "checkStatusForBook": "bookIndex",
    "checkStatusForBookWithoutModal": "currentBookIndex",
}


def _js_function(name):
    """按顶层缩进切出一个函数的源码（到下一个顶层 function 声明为止）。"""
    start = INDEX_HTML.index(f"function {name}(")
    end = INDEX_HTML.find("\n        function ", start + 1)
    return INDEX_HTML[start:end if end != -1 else len(INDEX_HTML)]


def test_every_poller_handles_stopped_status():
    """三套轮询都必须有 stopped 分支：清定时器 + 落 stopped 终态 + 重渲染卡片。"""
    for name, index_var in POLLERS.items():
        body = _js_function(name)
        assert "status.status === 'stopped'" in body, f"{name} 缺 stopped 分支"
        marker = body.index("status.status === 'stopped'")
        # 分支体到「处理中」注释为止，避免把后面的 catch 也算进来
        branch = body[marker:body.index("Processing", marker)]

        assert "clearInterval(intervalId)" in branch, f"{name} stopped 分支必须清定时器"
        assert "delete statusCheckIntervals[jobId]" in branch, (
            f"{name} stopped 分支必须清掉定时器登记"
        )
        assert f"myBooks[{index_var}].status = 'stopped'" in branch, (
            f"{name} stopped 分支必须把卡片刷成 stopped"
        )
        assert "renderBooks()" in branch, f"{name} stopped 分支必须重渲染卡片"
        # 停炉不是成功也不是失败：不许弹任何结果弹窗
        assert "showAlert" not in branch, f"{name} stopped 分支不得弹窗"
        assert "showSuccessModal" not in branch, f"{name} stopped 分支不得弹成功弹窗"


def test_poll_job_singleton_handles_stopped_status():
    """合并后的 pollJob 单例保留 stopped 收口：清表 + 落 stopped 终态 + 重渲染，且不弹窗。"""
    body = _js_function("pollJob")
    marker = body.index("status.status === 'stopped'")
    branch = body[marker:body.index("处理中", marker)]

    assert "clearInterval(intervalId)" in branch, "pollJob stopped 分支必须清定时器"
    assert "delete statusCheckIntervals[jobId]" in branch, (
        "pollJob stopped 分支必须清掉定时器登记"
    )
    assert "book.status = 'stopped'" in branch, "pollJob stopped 分支必须把卡片刷成 stopped"
    assert "renderBooks()" in branch, "pollJob stopped 分支必须重渲染卡片"
    assert "showAlert" not in branch, "pollJob stopped 分支不得弹窗"
    assert "showSuccessModal" not in branch, "pollJob stopped 分支不得弹成功弹窗"


def test_stop_success_alert_uses_stopped_title():
    """停炉提示显式传「已停炉」，不落到 showAlert 默认标题「铸成」。"""
    body = _js_function("stopBook")
    assert "showAlert('任务已停止', 'success', '已停炉')" in body
    assert "showAlert('任务已停止（服务器可能已重启）', 'success', '已停炉')" in body


def test_stop_confirm_copy_matches_available_actions():
    """确认文案不再承诺「随时重新开始」——stopped 卡片只有删除。"""
    body = _js_function("stopBook")
    assert "停止后可以随时重新开始" not in INDEX_HTML
    assert "停止后需要重新上传同一本书" in body


def test_terminal_cards_hide_skills_count():
    """停炉/失败卡片不得渲染「N 个技能」，0 容易被读成生成失败。"""
    body = _js_function("renderBooks")
    assert "${book.skills} 个技能" not in INDEX_HTML
    assert "${skillsCountHtml}" in body

    gate = "book.status !== 'stopped'"
    assert gate in body
    for status in ("failed", "error"):
        assert f"book.status !== '{status}'" in body, f"skills 计数 gating 缺 {status}"
