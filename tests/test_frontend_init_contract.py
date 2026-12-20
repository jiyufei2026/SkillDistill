"""首屏初始化契约（存量前端 bug 的回归钉子）。

仓库没有 JS 运行环境，只能对 `templates/index.html` 做文本断言，钉住以下几处：

- `startStatusPolling` 必须先有定义再被调用：首屏恢复「处理中」任务全靠它，
  未定义时 `loadData` 里抛 ReferenceError，被 catch 吞掉后轮询永不启动；
- `statusCheckIntervals` 必须用可变声明的 `let`：`clearAllStatusChecks()` 会整体
  重新赋值成 `{}`，声明成 `const` 时每次离开「藏金」页都抛 TypeError；
- `switchPage` 切到「藏金」前必须等首屏 `loadData()` 落地，否则会拿着空列表判定
  「没有处理中任务」；
- 后端返回的 `queued`/`pending` 必须归一成 `processing`：不归一既不出状态标签，
  也不命中首屏轮询分支；
- `logout` 必须清空 `myBooks` 与本地缓存：换号登录时旧账号的书单不能残留。
"""

from pathlib import Path
import re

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
    assert "pollJob(jobId, { mode: 'silent' })" in body, (
        "startStatusPolling 必须复用 pollJob 的静默模式"
    )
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
    assert "dataReadyPromise = loadData()" in INDEX_HTML or "dataReadyPromise = Promise.race([" in INDEX_HTML, (
        "DOMContentLoaded 里要把 loadData 的 Promise 记到 dataReadyPromise"
    )


def _js_block(name, end_marker):
    """切出 name 函数体，直到 end_marker（用于结束标记不是下一个顶层 function 的函数）。"""
    start = INDEX_HTML.index(f"function {name}(")
    end = INDEX_HTML.find(end_marker, start)
    assert end != -1, f"找不到 {name} 的结束标记：{end_marker}"
    return INDEX_HTML[start:end]


def _js_block_from(start_marker, end_marker):
    """从任意标记切一段源码（用于匿名回调，比如 DOMContentLoaded）。"""
    start = INDEX_HTML.index(start_marker)
    end = INDEX_HTML.find(end_marker, start)
    assert end != -1, f"找不到结束标记：{end_marker}"
    return INDEX_HTML[start:end]


def test_verify_code_reloads_user_skills_after_login():
    """登录成功后必须重拉技能，由 loadUserSkills 内部续轮询，不额外调 checkProcessingBooks。"""
    body = _js_block("verifyCode", "// Modify loadUserSkills")
    assert "authToken = result.token" in body, "登录成功分支应仍写入 token"
    assert "await loadUserSkills()" in body, (
        "verifyCode 成功后必须 await loadUserSkills()，重新拉取该用户的技能列表"
    )
    assert body.index("authToken = result.token") < body.index("await loadUserSkills()"), (
        "必须先拿到 token 再拉技能列表，否则请求会 401"
    )
    assert "checkProcessingBooks()" not in body, (
        "登录后不要再调 checkProcessingBooks()：loadUserSkills 已为 processing 起轮询，重复调用会白扫一遍"
    )


def test_load_user_skills_starts_polling_for_processing_books():
    """loadUserSkills 合并完 DB 记录后，必须为 processing 记录启动轮询。"""
    body = _js_function("loadUserSkills")
    assert "renderBooks()" in body, "loadUserSkills 仍要渲染卡片"
    assert "book.status === 'processing' && book.jobId" in body, (
        "loadUserSkills 要筛出 processing 记录启动轮询"
    )
    assert "startStatusPolling(book.jobId)" in body, (
        "首屏 processing 记录必须复用 startStatusPolling（即 pollJob 的 silent 模式）启动轮询"
    )
    assert body.index("renderBooks()") < body.index("startStatusPolling(book.jobId)"), (
        "先渲染再启动轮询，避免轮询回调找不到卡片"
    )
    assert "setInterval(" not in body, "不要新增第二/第三套轮询，统一走 startStatusPolling"


def test_load_user_skills_tolerates_empty_created_at():
    """在途任务的 created_at 可能是空串，不能让它抛 RangeError 中断整轮合并（否则登录后 0 卡）。"""
    body = _js_function("loadUserSkills")
    assert "new Date(dbSkill.created_at).toISOString()" not in body, (
        "不要直接对 created_at 调 toISOString()：空串会抛 RangeError"
    )
    assert "time: formatSkillTime(dbSkill.created_at)" in body, (
        "时间字段必须走 formatSkillTime，空值/非法值降级为空串"
    )

    helper = _js_block_from("function formatSkillTime(", "async function loadUserSkills(")
    assert "if (!value) return '';" in helper, "空值直接返回空串"
    assert "Number.isNaN(date.getTime())" in helper, "非法时间（Invalid Date）也要返回空串，不能抛错"


def test_progress_selectors_match_rendered_card():
    """轮询更新用的三个选择器必须与卡片模板一致，否则轮询跑起来卡片也不动。"""
    progress_body = _js_function("updateBookCardProgress")
    for selector in (
        "progress-bar-fill",
        "book-card-processing-label",
        "book-card-processing-step",
    ):
        assert f".{selector}" in progress_body, f"updateBookCardProgress 必须更新 .{selector}"
        assert f'class="{selector}"' in INDEX_HTML, f"卡片模板必须渲染 .{selector}"


def test_data_ready_promise_has_timeout_fallback():
    """dataReadyPromise 必须有 3–5 秒超时兜底，接口不 settle 时切页不能永远等下去。"""
    assert "dataReadyPromise = Promise.race([" in INDEX_HTML, (
        "dataReadyPromise 必须用 Promise.race 加超时兜底"
    )
    match = re.search(r"DATA_READY_TIMEOUT_MS\s*=\s*(\d+)", INDEX_HTML)
    assert match, "缺少 DATA_READY_TIMEOUT_MS 常量"
    timeout_ms = int(match.group(1))
    assert 3000 <= timeout_ms <= 5000, f"超时兜底应在 3–5 秒，当前 {timeout_ms}ms"

    body = _js_block_from("document.addEventListener('DOMContentLoaded'", "</script>")
    assert "Promise.race([" in body, "DOMContentLoaded 里要用 Promise.race 组装 dataReadyPromise"
    assert "loadData()" in body, "竞速里必须包含真正的首屏数据加载"
    assert "setTimeout(" in body, "竞速里必须包含超时兜底的定时器"
    assert body.index("Promise.race([") < body.index("loadData()") < body.index("setTimeout("), (
        "Promise.race 的数组里要先放 loadData()，再放超时兜底的 setTimeout"
    )
    assert "clearTimeout(dataReadyTimer)" in body, (
        "loadData 先完成时必须 clearTimeout，否则正常加载也会打超时 warn"
    )


def test_load_user_skills_normalizes_inflight_statuses():
    """queued/pending 必须归一成 processing，否则首屏不起轮询、卡片也不出状态标签。"""
    body = _js_function("loadUserSkills")
    assert "status: normalizeBookStatus(dbSkill.status)" in body, (
        "新增记录的状态必须经 normalizeBookStatus 归一"
    )
    assert "status = normalizeBookStatus(dbSkill.status)" in body, (
        "已存在记录的状态回写也要归一，否则 queued 会覆盖成 processing 之外的值"
    )
    assert "dbSkill.status," not in body and "status: dbSkill.status" not in body, (
        "不能把后端原始状态直接塞进 myBooks"
    )

    helper = _js_block("normalizeBookStatus", "async function loadData(")
    for raw in ("'queued'", "'pending'", "'processing'"):
        assert raw in helper, f"normalizeBookStatus 必须覆盖 {raw}"
    assert "return 'processing'" in helper, "queued/pending 一律归一成 processing"
    assert "return 'stopped'" in helper, "stopped 是终态，不能被折叠成 error"


def test_logout_clears_previous_account_books():
    """换号登录前必须清空 myBooks：否则 loadUserSkills 只是往旧数组里合并，旧账号卡片残留。"""
    body = _js_function("logout")
    assert "myBooks = []" in body, "logout 必须清空内存里的书单"
    assert "localStorage.removeItem('myBooks')" in body, (
        "本地缓存的 myBooks 也要清掉，否则未登录状态下会把旧账号书单读回来"
    )
    assert "clearAllStatusChecks()" in body, "旧账号的轮询定时器要一起停掉"
    assert "renderBooks()" in body, "清空后立即重渲染，避免界面还挂着上一个账号的卡片"
    assert body.index("myBooks = []") < body.index("renderBooks()"), (
        "先清空再渲染"
    )
