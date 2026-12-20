"""停炉轮询与「只有一套轮询」契约。

仓库没有 JS 运行环境，只能对 `templates/index.html` 做文本契约断言，钉住八处
（与文件内 8 个用例一一对应）：

- `pollJob` 的 mode 只认白名单：拼错按默认模式跑并留痕，不能靠 `||` 静默降级；
- 轮询实现只有 `pollJob` 一份：定义 / `/api/status` 请求点 / 定时器登记点的数量
  必须都是 1，再复制一套轮询出来会立刻让等式不成立；
- 每个轮询实现的 stopped 分支都走 `markJobStopped()`：清定时器、清定时器登记；
- `markJobStopped()` 是 stopped 终态的唯一落点：落终态、写「已手动停止」、重渲染，
  且不弹成功/失败弹窗；
- `pollJob` 遇到 `/api/status` 404 必须停表（清 interval + 清登记），不能每秒空转；
- 停炉成功提示用「已停炉」标题，不走 showAlert 的默认标题「铸成」；
- 终态卡片不再渲染「N 个技能」，避免 0 被读成「生成失败」；
- 停止确认文案不再承诺不存在的「重新开始」入口。
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")

# 轮询实现清单。两套遗留实现（首屏恢复、上传后）都已迁进 pollJob，清单为空，
# 下面的等式断言收敛为「只有一套轮询」。此清单只减不增：再往里加名字说明又分叉了。
LEGACY_POLLERS = ()
POLL_IMPLEMENTATIONS = ("pollJob",) + LEGACY_POLLERS


def _js_function(name):
    """按顶层缩进切出一个函数的源码（到下一个顶层 function 声明为止）。"""
    start = INDEX_HTML.index(f"function {name}(")
    end = INDEX_HTML.find("\n        function ", start + 1)
    return INDEX_HTML[start:end if end != -1 else len(INDEX_HTML)]


def _js_block_from(start_marker, end_marker):
    """从任意标记切一段源码（用于不在顶层 function 边界上的常量声明）。"""
    start = INDEX_HTML.index(start_marker)
    end = INDEX_HTML.find(end_marker, start)
    assert end != -1, f"找不到结束标记：{end_marker}"
    return INDEX_HTML[start:end]


def test_poll_job_mode_is_whitelisted():
    """mode 只认白名单：拼错按默认模式跑并留痕，不能靠 `||` 静默降级。"""
    whitelist = _js_block_from("const POLL_MODES =", "const POLL_INTERVAL_MS")
    assert "'silent'" in whitelist and "'notify'" in whitelist, "白名单必须覆盖两种模式"
    assert "'modal'" not in INDEX_HTML, "modal 模式已删除，不能留在白名单或调用点"

    body = _js_function("pollJob")
    assert "POLL_MODES.includes(options.mode)" in body, "mode 必须过白名单校验"
    assert "console.warn" in body, "未知 mode 必须留痕，不能静默按默认值处理"
    assert "options.mode || " not in body, "不能再靠 || 默认值吃掉拼写错误"


def test_polling_loop_is_not_duplicated():
    """轮询只剩 pollJob 一套：复制实现会让请求点/登记点数量超出 1。

    成文约束（流程约束，测试无法自动拦截）：`LEGACY_POLLERS` 只减不增。两套遗留
    实现（首屏恢复、上传后）已全部迁完，清单清零、等式收敛为 1；此后任何 PR 若
    把名字加回清单，或另起一套轮询，都应在评审时直接退回。
    """
    assert POLL_IMPLEMENTATIONS == ("pollJob",), (
        "轮询实现清单必须收敛为只有 pollJob，遗留实现不得回潮"
    )

    for name in POLL_IMPLEMENTATIONS:
        assert INDEX_HTML.count(f"function {name}(") == 1, f"{name} 只能有一份定义"

    expected = len(POLL_IMPLEMENTATIONS)
    assert INDEX_HTML.count("/api/status/${jobId}") == expected, (
        f"/api/status 请求点必须与轮询实现一一对应（当前应为 {expected} 处），"
        "多一处就说明又复制了一套轮询"
    )
    assert INDEX_HTML.count("statusCheckIntervals[jobId] = intervalId") == expected, (
        f"定时器登记点必须与轮询实现一一对应（当前应为 {expected} 处）"
    )
    assert INDEX_HTML.count("setInterval(async () => {") == expected, (
        f"轮询类 setInterval 注册点必须与轮询实现一一对应（当前应为 {expected} 处）"
    )


def test_every_poller_reuses_single_stopped_sink():
    """所有轮询实现的 stopped 分支都走 markJobStopped()：清表 + 落终态，且不弹窗。"""
    for name in POLL_IMPLEMENTATIONS:
        body = _js_function(name)
        assert "status.status === 'stopped'" in body, f"{name} 缺 stopped 分支"
        marker = body.index("status.status === 'stopped'")
        # 分支止于下一个 else（代码文本，不依赖注释文案）
        branch = body[marker:body.index("} else", marker)]

        assert "clearInterval(intervalId)" in branch, f"{name} stopped 分支必须清定时器"
        assert "delete statusCheckIntervals[jobId]" in branch, (
            f"{name} stopped 分支必须清掉定时器登记"
        )
        assert "markJobStopped(jobId)" in branch, (
            f"{name} stopped 分支必须落到统一终态 markJobStopped()"
        )
        # 停炉不是成功也不是失败：不许弹任何结果弹窗
        assert "showAlert" not in branch, f"{name} stopped 分支不得弹窗"
        assert "showSuccessModal" not in branch, f"{name} stopped 分支不得弹成功弹窗"


def test_mark_job_stopped_is_single_terminal_sink():
    """stopped 终态只有 markJobStopped() 一个落点，且不夹带任何弹窗。"""
    body = _js_function("markJobStopped")
    assert "book.status = 'stopped'" in body, "终态落点必须把卡片刷成 stopped"
    assert "book.currentStep = '已手动停止'" in body, "进度文案要写「已手动停止」"
    assert "delete book.error" in body, "停炉不保留上一次的失败原因"
    assert "saveData()" in body and "renderBooks()" in body, "落终态后要持久化并重渲染"
    assert "showAlert" not in body and "showSuccessModal" not in body, "终态落点不得弹窗"

    assert INDEX_HTML.count("markJobStopped(jobId);") == len(POLL_IMPLEMENTATIONS), (
        "每个轮询实现的 stopped 分支都要调到这个落点"
    )


def test_poll_job_stops_polling_on_404():
    """404 收口：落 failed 终态、写对原因、进度归零、停表，且只有 notify 才弹窗。"""
    body = _js_function("pollJob")
    marker = body.index("includes('404')")
    branch = body[marker:]

    assert "clearInterval(intervalId)" in branch, "404 分支必须 clearInterval"
    assert "delete statusCheckIntervals[jobId]" in branch, "404 分支必须清掉定时器登记"

    assert "myBooks[bookIndex].status = 'failed'" in branch, "404 必须把卡片刷成 failed"
    assert "myBooks[bookIndex].error = '任务状态丢失（服务器可能已重启），请重新上传文件'" in branch, (
        "404 的错误原因文案不能漂移，用户据此判断要不要重传"
    )
    assert "myBooks[bookIndex].progress = 0" in branch, "404 必须把进度归零，否则卡片停在半截"
    assert "saveData()" in branch and "renderBooks()" in branch, "落失败态后要持久化并重渲染"

    # 弹窗必须被 if (notify) 包住：silent 模式（首屏恢复）不得弹
    guarded = branch[branch.index("if (notify)"):]
    assert "showAlert(" in guarded, "404 的错误弹窗不能丢"
    assert "}" not in guarded[:guarded.index("showAlert(")], (
        "showAlert 必须在 if (notify) 块内，silent 模式不得弹窗"
    )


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
