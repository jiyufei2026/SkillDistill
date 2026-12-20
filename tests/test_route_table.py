"""路由表快照测试：拆分 app.py 前锁定「对外行为不变」的基线。

只断言 Flask `app.url_map` 暴露的对外契约（rule / methods / endpoint），
不碰任何业务实现细节：

- 新增、删除路由，或改动 HTTP 方法 → 用例变红，并打印缺失 / 多出的条目；
- endpoint 改名 → 默认变红，必须在 `ENDPOINT_RENAME_ALLOWLIST` 里显式登记；
  登记后若实际又改回旧名，白名单会被判为「过期条目」而失败，避免悄悄失效；
- 全程离线：复用 conftest 的 tests/stubs 替身，不连 Supabase / S3 / 短信。

快照口径：16 条业务路由 + Flask 内置 static，合计 17 条；数字以实际运行结果为准，
表里每一条都对应 `app.py` 里一个 `@app.route`。HEAD / OPTIONS 是 Flask 自动补的，
不写进期望表，由 `_declared_methods()` 归一化后比较；显式声明的 OPTIONS 不是自动补的，
会被保留进快照，因此同样能变红。

除 rule / methods / endpoint 外，还锁住每条路由的 Flask 路由开关
`provide_automatic_options` 与 `strict_slashes`（见 `EXPECTED_RULE_FLAGS`）：
关闭自动 OPTIONS 会让 `OPTIONS` 请求从 200 变成 405，关闭严格斜杠会让 `/api/jobs/`
从 404 变成 200（两者均在本仓库实测），都改了对外行为。归一化只能看见「方法集合」，
看不见这两个开关，所以必须单独断言。

边界（阶段 8 拆分 app.py 时勿误用）：
本文件**只锁路由表面**——rule 字符串、HTTP 方法集合、endpoint 名、路由开关。
**不锁响应体**：状态码、JSON 字段、鉴权分支由 `tests/test_route_contracts.py` 负责，
不要往这里补响应断言，也不要把响应契约挪到这里。
"""

import pytest

# rule -> 显式声明的方法集合（不含 Flask 自动补的 HEAD / OPTIONS）
EXPECTED_ROUTES = {
    "/": frozenset({"GET"}),
    "/api/auth/logout": frozenset({"POST"}),
    "/api/auth/send-code": frozenset({"POST"}),
    "/api/auth/verify-code": frozenset({"POST"}),
    "/api/delete/<job_id>": frozenset({"DELETE"}),
    "/api/featured-skills": frozenset({"GET"}),
    "/api/jobs": frozenset({"GET"}),
    "/api/local-download/<path:filename>": frozenset({"GET"}),
    "/api/metadata/<job_id>": frozenset({"GET"}),
    "/api/skill/<job_id>/<skill_file>": frozenset({"GET"}),
    "/api/status/<job_id>": frozenset({"GET"}),
    "/api/stop/<job_id>": frozenset({"POST"}),
    "/api/upload": frozenset({"POST"}),
    "/api/user/skills": frozenset({"GET"}),
    "/api/user/status": frozenset({"GET"}),
    "/download/<job_id>": frozenset({"GET"}),
    "/static/<path:filename>": frozenset({"GET"}),
}

# rule -> 期望 endpoint 名。endpoint 是 `url_for()` 与重定向的锚点，拆分时最易被顺手改掉。
EXPECTED_ENDPOINTS = {
    "/": "index",
    "/api/auth/logout": "logout",
    "/api/auth/send-code": "send_verification_code",
    "/api/auth/verify-code": "verify_code_and_login",
    "/api/delete/<job_id>": "delete_job",
    "/api/featured-skills": "get_featured_skills",
    "/api/jobs": "list_jobs",
    "/api/local-download/<path:filename>": "local_download",
    "/api/metadata/<job_id>": "get_metadata",
    "/api/skill/<job_id>/<skill_file>": "get_skill_file",
    "/api/status/<job_id>": "get_status",
    "/api/stop/<job_id>": "stop_job",
    "/api/upload": "upload_pdf",
    "/api/user/skills": "get_user_skills",
    "/api/user/status": "get_user_status",
    "/download/<job_id>": "download_result",
    "/static/<path:filename>": "static",
}

# rule -> (provide_automatic_options, strict_slashes)。
# 期望值来自 Flask 3.0.0 / Werkzeug 3.0.1 实测的默认值（全部为 True），不是照抄文档：
# - provide_automatic_options=True：未显式声明 OPTIONS，由 Flask 自动回 200（实测 /api/jobs）；
# - strict_slashes=True：带尾斜杠的路径不互相重定向，`/api/jobs/` 必须是 404（实测）。
# 改任何一条都会改变对外行为，拆分 app.py 时必须逐条确认，不许集体放宽。
EXPECTED_RULE_FLAGS = {
    "/": (True, True),
    "/api/auth/logout": (True, True),
    "/api/auth/send-code": (True, True),
    "/api/auth/verify-code": (True, True),
    "/api/delete/<job_id>": (True, True),
    "/api/featured-skills": (True, True),
    "/api/jobs": (True, True),
    "/api/local-download/<path:filename>": (True, True),
    "/api/metadata/<job_id>": (True, True),
    "/api/skill/<job_id>/<skill_file>": (True, True),
    "/api/status/<job_id>": (True, True),
    "/api/stop/<job_id>": (True, True),
    "/api/upload": (True, True),
    "/api/user/skills": (True, True),
    "/api/user/status": (True, True),
    "/download/<job_id>": (True, True),
    "/static/<path:filename>": (True, True),
}

# 允许的 endpoint 改名：rule -> 可接受的新 endpoint 名集合。
# 默认空表即「任何改名都算破坏」，拆分时确需改名再逐条登记，并同步更新 EXPECTED_ENDPOINTS。
ENDPOINT_RENAME_ALLOWLIST = {}

STATIC_RULE = "/static/<path:filename>"

# 业务路由条数（不含 static）；static 条数由 Flask 内置提供，单独校验。
EXPECTED_BUSINESS_ROUTE_COUNT = 16

ALLOWED_METHODS = frozenset({"GET", "POST", "DELETE"})


def _declared_methods(rule) -> frozenset:
    """归一化方法集合：只剥离 Flask 自动补齐的 OPTIONS，以及随 GET 自动出现的 HEAD。

    判定依据是 `rule.provide_automatic_options`：Flask 只在显式方法里没有 OPTIONS 时
    才自动补 OPTIONS 并把该开关置为 True；一旦路由自己写了 `methods=[..., 'OPTIONS']`，
    开关会被置为 False。所以开关为真才代表 OPTIONS 是框架自动补的、可以归一化掉；
    开关为假时 OPTIONS 是写死在路由上的对外行为，必须留在集合里参与比对。
    """
    methods = set(rule.methods or ())
    if rule.provide_automatic_options:
        methods.discard("OPTIONS")
    if "GET" in methods:
        methods.discard("HEAD")
    return frozenset(methods)


def _route_snapshot(flask_app) -> dict:
    return {rule.rule: _declared_methods(rule) for rule in flask_app.url_map.iter_rules()}


def _rule_flags_snapshot(flask_app) -> dict:
    return {
        rule.rule: (rule.provide_automatic_options, rule.strict_slashes)
        for rule in flask_app.url_map.iter_rules()
    }


def _endpoint_snapshot(flask_app) -> dict:
    return {rule.rule: rule.endpoint for rule in flask_app.url_map.iter_rules()}


def _format_route_diff(actual: dict, expected: dict) -> str:
    """生成可读差异：缺了哪条、多了哪条、方法变了的逐条列出。"""
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = sorted(
        rule for rule in set(actual) & set(expected) if actual[rule] != expected[rule]
    )

    lines = []
    for rule in missing:
        lines.append(f"  缺失路由: {rule}  期望 methods={sorted(expected[rule])}")
    for rule in extra:
        lines.append(f"  多出路由: {rule}  实际 methods={sorted(actual[rule])}")
    for rule in changed:
        lines.append(
            f"  方法变更: {rule}  期望={sorted(expected[rule])} 实际={sorted(actual[rule])}"
        )
    if not lines:
        lines.append("  （无差异）")
    return "\n".join(lines)


def test_route_table_matches_snapshot(flask_app):
    """(rule, methods) 集合与快照完全一致；任何增删改都在 diff 里指名道姓。"""
    actual = _route_snapshot(flask_app)
    expected = dict(EXPECTED_ROUTES)

    diff = _format_route_diff(actual, expected)
    assert actual == expected, (
        "路由表与快照不一致（拆分 app.py 时如属预期变更，请同步更新 EXPECTED_ROUTES "
        "并在 PR 说明里写明影响面）：\n" + diff
    )


def test_route_count_matches_actual_runtime(flask_app):
    """总条数 = 业务路由 + static；先确认当前实际值，再与表逐项对齐。"""
    actual = _route_snapshot(flask_app)
    business = {rule for rule in actual if rule != STATIC_RULE}
    static = {rule for rule in actual if rule == STATIC_RULE}

    assert len(static) == 1, f"static 路由应恰好 1 条，实际 {sorted(static)}"
    assert len(business) == EXPECTED_BUSINESS_ROUTE_COUNT, (
        f"业务路由应为 {EXPECTED_BUSINESS_ROUTE_COUNT} 条，实际 {len(business)} 条："
        f"{sorted(business)}"
    )
    # 总线数由两张表推导，不凭印象写死
    expected_total = EXPECTED_BUSINESS_ROUTE_COUNT + len(
        [rule for rule in EXPECTED_ROUTES if rule == STATIC_RULE]
    )
    assert len(actual) == expected_total, (
        f"url_map 共 {len(actual)} 条，期望 {expected_total} 条（business + static）"
    )


def test_endpoints_match_explicit_whitelist(flask_app):
    """endpoint 名单独一列断言；改名必须登记白名单，默认不允许静默变化。"""
    actual = _endpoint_snapshot(flask_app)

    problems = []
    for rule, expected_endpoint in EXPECTED_ENDPOINTS.items():
        if rule not in actual:
            problems.append(f"  缺失路由: {rule}（无法校验 endpoint={expected_endpoint}）")
            continue
        if actual[rule] == expected_endpoint:
            continue
        allowed = ENDPOINT_RENAME_ALLOWLIST.get(rule, frozenset())
        if actual[rule] not in allowed:
            problems.append(
                f"  endpoint 变更: {rule}  期望={expected_endpoint} 实际={actual[rule]}"
                "（确需改名请登记 ENDPOINT_RENAME_ALLOWLIST）"
            )

    for rule in sorted(set(actual) - set(EXPECTED_ENDPOINTS)):
        problems.append(f"  多出路由: {rule}  实际 endpoint={actual[rule]}")

    assert not problems, "endpoint 快照不一致：\n" + "\n".join(problems)


def test_endpoint_rename_allowlist_has_no_stale_entries(flask_app):
    """白名单只放行「真的用到了」的改名，否则拆完一轮后它就成了永久豁免。"""
    actual = _endpoint_snapshot(flask_app)
    stale = []

    for rule, allowed in ENDPOINT_RENAME_ALLOWLIST.items():
        if rule not in actual:
            stale.append(f"  {rule}: 路由已不存在，白名单条目应删除")
        elif actual[rule] not in allowed:
            stale.append(
                f"  {rule}: 白名单登记 {sorted(allowed)}，但实际 endpoint={actual[rule]}"
            )
        elif actual[rule] == EXPECTED_ENDPOINTS.get(rule):
            stale.append(f"  {rule}: 已回到期望名 {actual[rule]}，白名单条目应删除")

    assert not stale, "ENDPOINT_RENAME_ALLOWLIST 存在过期条目：\n" + "\n".join(stale)


def test_rules_use_only_expected_http_verbs(flask_app):
    """每条路由至少声明一个方法，且只出现 GET / POST / DELETE，防止顺手加 PATCH/PUT。"""
    snapshot = _route_snapshot(flask_app)

    empty = sorted(rule for rule, methods in snapshot.items() if not methods)
    unexpected = {
        rule: sorted(methods - ALLOWED_METHODS)
        for rule, methods in snapshot.items()
        if methods - ALLOWED_METHODS
    }

    message = []
    if empty:
        message.append(f"  未声明任何显式方法: {empty}")
    if unexpected:
        message.append(f"  出现预期外的方法: {unexpected}")
    assert not message, "HTTP 方法集合异常：\n" + "\n".join(message)


def test_rule_flags_match_snapshot(flask_app):
    """逐条断言路由开关：自动 OPTIONS 与严格斜杠都必须保持实测默认值。"""
    actual = _rule_flags_snapshot(flask_app)

    problems = []
    for rule, expected in EXPECTED_RULE_FLAGS.items():
        if rule not in actual:
            problems.append(f"  缺失路由: {rule}（无法校验路由开关）")
            continue
        if actual[rule] != expected:
            problems.append(
                f"  开关变更: {rule}  期望 provide_automatic_options={expected[0]!r} "
                f"strict_slashes={expected[1]!r}  实际 "
                f"provide_automatic_options={actual[rule][0]!r} "
                f"strict_slashes={actual[rule][1]!r}"
            )
    for rule in sorted(set(actual) - set(EXPECTED_RULE_FLAGS)):
        problems.append(f"  多出路由: {rule}  实际开关={actual[rule]}")

    assert not problems, (
        "路由开关与快照不一致（会自动 OPTIONS 变成 405、尾斜杠从 404 变 200）：\n"
        + "\n".join(problems)
    )


class _FakeRule:
    """只为验证归一化语义的最小替身，不需要真实 Flask app。"""

    def __init__(self, methods, provide_automatic_options):
        self.methods = methods
        self.provide_automatic_options = provide_automatic_options


def test_declared_methods_strips_only_auto_added_options():
    """自动补的 OPTIONS 被剥离；显式声明的 OPTIONS 必须留下，让快照比对变红。"""
    auto_added = _FakeRule({"GET", "HEAD", "OPTIONS"}, True)
    explicitly_declared = _FakeRule({"GET", "HEAD", "OPTIONS"}, False)
    automatic_options_disabled = _FakeRule({"GET", "HEAD"}, False)

    assert _declared_methods(auto_added) == frozenset({"GET"})
    assert _declared_methods(explicitly_declared) == frozenset({"GET", "OPTIONS"})
    # 关掉自动 OPTIONS 后方法集合和正常路由一模一样，归一化看不见——
    # 这正是必须另有 test_rule_flags_match_snapshot 的原因。
    assert _declared_methods(automatic_options_disabled) == frozenset({"GET"})


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        ("/api/status/<job_id>", frozenset({"GET"})),
        ("/api/stop/<job_id>", frozenset({"POST"})),
        ("/api/delete/<job_id>", frozenset({"DELETE"})),
        ("/download/<job_id>", frozenset({"GET"})),
        ("/api/upload", frozenset({"POST"})),
        ("/api/auth/send-code", frozenset({"POST"})),
        ("/api/jobs", frozenset({"GET"})),
        ("/api/local-download/<path:filename>", frozenset({"GET"})),
    ],
)
def test_key_route_methods(flask_app, rule, expected):
    """关键路由逐个点名：只允许唯一方法，不能用 methods=['GET','POST'] 一锅端。"""
    rules = {item.rule: item for item in flask_app.url_map.iter_rules()}
    assert rule in rules, f"路由不存在: {rule}；现有路由：{sorted(rules)}"

    actual = _declared_methods(rules[rule])
    assert actual == expected, f"{rule} 方法与快照不符：期望 {sorted(expected)}，实际 {sorted(actual)}"


def test_static_rule_is_flask_builtin(flask_app):
    """static 由 Flask 内置提供，endpoint 固定为 'static'，不要被业务路由顶掉。"""
    rules = {item.rule: item for item in flask_app.url_map.iter_rules()}
    assert STATIC_RULE in rules, f"缺少 Flask 内置 static 路由：{sorted(rules)}"
    assert rules[STATIC_RULE].endpoint == "static"
    assert _declared_methods(rules[STATIC_RULE]) == frozenset({"GET"})


def test_snapshot_message_reports_missing_and_extra():
    """自检差异格式化本身：缺一条、多一条时，文案必须都说清楚。"""
    expected = {"/a": frozenset({"GET"}), "/b": frozenset({"POST"})}
    actual = {"/a": frozenset({"GET"}), "/c": frozenset({"DELETE"})}

    diff = _format_route_diff(actual, expected)
    assert "缺失路由: /b" in diff
    assert "多出路由: /c" in diff
    assert "方法变更" not in diff
