"""前端鉴权头契约（阶段 7 收尾：请求鉴权头统一）。

`templates/index.html` 是无构建的原生 SPA，仓库没有 JS 运行环境，沿用
`tests/test_frontend_init_contract.py` 的文本断言方式，钉住三件事：

- 鉴权头只有 `authHeaders()` 一处拼装，`authFetch()` 与上传 XHR 共用它，
  未登录时不能发「Bearer null」；
- 带鉴权的路由（状态轮询、我的技能、用户状态、精选技能）一律走 `authFetch`，
  不再各写一份手拼 header 的 `fetch`；
- 公开路由（发码 / 校验码）继续用裸 `fetch`，不带 Authorization。
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")

# 需要带 token 的路由字面量
AUTHED_ROUTES = (
    "/api/status/",
    "/api/user/skills",
    "/api/user/status",
    "/api/featured-skills",
    "/download/", "/api/stop/", "/api/delete/", "/api/metadata/", "/api/skill/",
)


def _js_function(name):
    """按顶层缩进切出一个函数的源码（到下一个顶层 function 声明为止）。"""
    start = INDEX_HTML.index(f"function {name}(")
    end = INDEX_HTML.find("\n        function ", start + 1)
    return INDEX_HTML[start:end if end != -1 else len(INDEX_HTML)]


def _js_block_from(start_marker, end_marker):
    """从任意标记切一段源码（用于不在顶层 function 边界上的片段）。"""
    start = INDEX_HTML.index(start_marker)
    end = INDEX_HTML.find(end_marker, start)
    assert end != -1, f"找不到结束标记：{end_marker}"
    return INDEX_HTML[start:end]


def test_auth_headers_only_adds_token_when_present():
    """鉴权头只在有 token 时拼 Bearer，未登录不能带空 token。"""
    body = _js_block_from("function authHeaders(", "async function authFetch(")
    assert "if (authToken)" in body, "authHeaders 必须先判断是否已登录"
    assert "headers['Authorization'] = `Bearer ${authToken}`" in body
    assert INDEX_HTML.count("Bearer ${authToken}") == 1, (
        "Bearer 只能在 authHeaders 拼一次，冒号写法（headers: { 'Authorization': `Bearer ...` }）也算手拼"
    )


def test_auth_fetch_reuses_auth_headers():
    """authFetch 必须复用 authHeaders，而不是再拼一份头。"""
    body = _js_function("authFetch")
    assert "authHeaders(options.headers)" in body, "authFetch 必须复用 authHeaders"
    assert "Bearer ${authToken}" not in body, "authFetch 不能再自己拼 Bearer"
    assert "response.status === 401" in body and "response.status === 403" in body, (
        "401/403 分支要保持"
    )
    assert "return null" in body, "鉴权失败返回 null，调用方据此停表"
    assert "authFetch('/api/user/skills', { quiet: true })" in _js_function("loadData"), "首屏 loadData 必须 quiet"
    assert "quiet: true" in _js_function("checkUserStatus"), "首屏 token 校验必须 quiet"


def test_authed_routes_go_through_auth_fetch():
    """带鉴权的路由一律走 authFetch，不能再有手拼 header 的裸 fetch。"""
    for route in AUTHED_ROUTES:
        assert f"authFetch(`{route}" in INDEX_HTML or f"authFetch('{route}" in INDEX_HTML, (
            f"{route} 必须走 authFetch"
        )
        assert f"fetch(`{route}" not in INDEX_HTML, f"{route} 不能再用裸 fetch"
        assert f"fetch('{route}" not in INDEX_HTML, f"{route} 不能再用裸 fetch"


def test_public_routes_stay_headerless():
    """发码 / 校验码是公开路由，未登录也要能调，不带 Authorization。"""
    for route in ("/api/auth/send-code", "/api/auth/verify-code"):
        assert f"fetch('{route}'" in INDEX_HTML, f"{route} 仍是公开请求，走裸 fetch"
        assert f"authFetch('{route}'" not in INDEX_HTML, f"{route} 不该走 authFetch"

    body = _js_block_from("async function sendVerificationCode(", "async function verifyCode(")
    assert "Authorization" not in body, "发码请求不能带鉴权头"


def test_upload_xhr_uses_shared_headers():
    """上传 XHR 与 authFetch 共用鉴权头，不能无条件写 `Bearer ${authToken}`。"""
    body = _js_block_from("const xhr = new XMLHttpRequest();", "xhr.send(formData);")
    assert "authHeaders()" in body, "上传 XHR 必须复用 authHeaders"
    assert "xhr.setRequestHeader(name, uploadHeaders[name])" in body, (
        "鉴权头要按 authHeaders 的返回逐条设置"
    )
    assert "Bearer ${authToken}" not in body, "未登录时不能再发「Bearer null」"


def test_poll_job_stops_when_auth_fetch_returns_null():
    """authFetch 401/403 返回 null：轮询要停表，不能每秒空转或读 null.ok 崩掉。"""
    body = _js_function("pollJob")
    marker = body.index("authFetch(`/api/status/${jobId}`)")
    branch = body[marker:body.index("if (!response.ok)", marker)]

    assert "if (!response)" in branch, "必须先处理 authFetch 返回 null"
    assert "clearInterval(intervalId)" in branch, "鉴权失败要停表"
    assert "delete statusCheckIntervals[jobId]" in branch, "鉴权失败要清掉定时器登记"
