"""前端 XSS 契约（阶段 7 缺口：LLM 产物 / 上传内容直出 innerHTML）。

`templates/index.html` 是无构建的原生 SPA，仓库里没有 JS 运行环境，这里沿用
`tests/test_frontend_init_contract.py` 的做法：对源码做文本断言，钉住 4 个已确认
注入点的**构造方式**，防止后续改动把 `escapeHtml` 或 `data-*` 事件委托改回字符串拼接。

覆盖的注入点：
1. `renderMarkdownEnhanced` 里的 `skillMeta.name/description`、章节标题、段落、列表项；
2. `renderBooks` 里的书名、技能名、失败原因、进度文案；
3. 旧 `renderMarkdown` 完全不做转义；
4. `skillId` / `jobId` 直接拼进 `onclick`，内容带单引号就能跳出属性执行脚本；
5. 三个弹窗 helper（`showSuccessModal` / `showErrorModal` / `showConfirmModal`）
   把入参直接塞 `innerHTML`，上传失败文案与 `/api/status` 的 `status.error` 都能流进来。

文本契约只管「有没有按安全方式拼」，真实浏览器不执行脚本由 PR 里的 Chrome 手工验证
（`<img src=x onerror=...>` + 带单引号的技能名/章节内容）。
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = (REPO_ROOT / "templates" / "index.html").read_text(encoding="utf-8")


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


def _css_rule(selector):
    """按选择器切出一条 CSS 规则（到第一个右花括号为止）。"""
    start = INDEX_HTML.index(f"        {selector} {{")
    end = INDEX_HTML.index("}", start)
    return INDEX_HTML[start:end]


def test_escape_html_and_attr_helpers_exist():
    """文本用 escapeHtml（textContent 序列化），属性额外走 escapeAttr（补引号）。"""
    html_fn = _js_block_from("function escapeHtml(", "function escapeAttr(")
    assert "textContent" in html_fn, "escapeHtml 必须用 textContent 序列化，不能手写正则"
    assert "String(text)" in html_fn, "escapeHtml 要把非字符串值归一，避免 'undefined' 上线"

    attr_fn = _js_block_from("function escapeAttr(", "function renderInlineMarkdown(")
    assert "escapeHtml(" in attr_fn, "escapeAttr 应复用 escapeHtml"
    assert "&quot;" in attr_fn and "&#39;" in attr_fn, (
        "属性上下文必须转义双/单引号：textContent→innerHTML 不会转义引号，"
        "一个引号就能跳出 value=\"...\""
    )


def test_inline_markdown_escapes_before_adding_tags():
    """行内 markdown 先转义再回填 <strong>；顺序反了会把自己生成的标签也转义。"""
    body = _js_block_from("function renderInlineMarkdown(", "// 后端 /api/user/skills")
    assert "escapeHtml(text)" in body, "renderInlineMarkdown 必须整体转义"
    assert body.index("escapeHtml(text)") < body.index("<strong"), "必须先转义再插标签"
    # 旧写法（直接对原文 replace 出 <strong>）不能回潮
    assert INDEX_HTML.count('<strong class="content-bold">$1</strong>') == 1, (
        '<strong class="content-bold"> 的拼装只能留在 renderInlineMarkdown 一处'
    )


def test_markdown_enhanced_escapes_skill_meta_and_titles():
    """注入点 1：skillMeta 与章节标题（H2/H3）直接来自 LLM 产物，必须转义。"""
    body = _js_function("renderMarkdownEnhanced")
    assert "${escapeHtml(chineseName)}" in body, "skillMeta.name 必须转义"
    assert "${escapeHtml(description)}" in body, "skillMeta.description 必须转义"
    assert 'class="content-h3">${escapeHtml(content)}' in body, "H2 标题必须转义"
    assert 'class="content-h4">${escapeHtml(content)}' in body, "H3 标题必须转义"
    # 章节标签是查表得到的固定文案，但标题本身不能再原样拼接
    assert 'class="content-h3">${content}' not in body
    assert 'class="content-h4">${content}' not in body


def test_markdown_enhanced_escapes_paragraphs_and_list_items():
    """注入点 1：段落与列表项（含「执行步骤」卡片）同样是 LLM 原文。"""
    body = _js_function("renderMarkdownEnhanced")
    assert "${renderInlineMarkdown(line)}" in body, "普通段落必须走 renderInlineMarkdown"
    assert "listItems.push(renderInlineMarkdown(content))" in body, (
        "无序/有序列表项在收集时就要转义，closeList 是原样插入的"
    )
    assert "listItems.push(content)" not in body, "列表项不能再存原文"
    assert "${item}" in body, "listItems 里已经是转义后的 HTML（renderInlineMarkdown 产物）"


def test_render_books_escapes_book_fields():
    """注入点 2：书名、技能名、失败原因、进度文案都来自上传文件与后端任务。"""
    body = _js_function("renderBooks")
    assert "${escapeHtml(displayTitle)}" in body, "书名必须转义"
    assert "${escapeHtml(name)}" in body, "技能名（卡片题刻）必须转义"
    assert "${escapeHtml(failReason)}" in body, "失败原因必须转义"
    assert "${escapeHtml(book.currentStep || '处理中...')}" in body, "进度文案必须转义"
    assert "${escapeHtml(dateStr)}" in body, "日期字段也要转义"
    # 失败原因/书名不能留原样插值（书名本身会被包 《》 再进 HTML）
    assert 'class="book-card-source">${displayTitle}' not in body
    assert "${failReason}" not in body
    assert "${book.currentStep" not in body
    assert "${dateStr}" not in body


def test_render_books_has_no_inline_onclick():
    """注入点 4：jobId 拼 onclick 时一个单引号就能跳出属性，统一改 data-* + 委托。"""
    body = _js_function("renderBooks")
    assert "onclick=" not in body, "renderBooks 不能再生成内联 onclick"
    assert "openSkillDetail('${" not in INDEX_HTML
    assert "stopBook('${" not in INDEX_HTML
    assert "downloadSkill('${" not in INDEX_HTML
    assert 'data-action="open-detail"' in body
    assert 'data-action="stop"' in body
    assert 'data-action="download"' in body
    assert 'data-action="toggle-public"' in body
    assert 'data-action="delete"' in body
    assert 'data-job-id="${jobIdAttr}"' in body, "jobId 必须经 escapeAttr 进属性"
    assert "escapeAttr(book.jobId" in body, "jobId 必须先过 escapeAttr"
    # 进度条宽度只能是数字
    assert "Number(book.progress)" in body, "进度百分比要归一成数字再进 style"


def test_books_grid_delegation_is_bound_once_and_reads_dataset():
    """委托挂在 #booksGrid 上（innerHTML 重写不会丢），从 data-* 读回参数。"""
    body = _js_function("setupBooksGridDelegation")
    assert "addEventListener('click'" in body, "必须注册点击委托"
    assert "delegationBound" in body, "重复渲染不能重复绑定"
    assert "closest('[data-action]')" in body, "按最近的 data-action 分发"
    assert "dataset.jobId" in body, "jobId 从 dataset 读回"
    assert "dataset.bookIndex" in body, "下标从 dataset 读回"
    for action in ("open-detail", "stop", "download", "toggle-public", "delete"):
        assert f"'{action}'" in body, f"委托必须处理 {action}"
    assert "setupBooksGridDelegation()" in _js_function("renderBooks"), "渲染后要确保委托已绑定"


def test_skill_directory_uses_data_attribute_not_onclick():
    """注入点 4：skill_id 来自包内文件名，拼 onclick 会破坏属性。"""
    items = _js_block_from(
        "const skillItems = skillsList.map(",
        "directoryEl.innerHTML = skillItems.join('');",
    )
    assert "onclick=" not in items, "目录项不能再拼内联 onclick"
    assert 'data-skill-id="${escapeAttr(skillIdText)}"' in items, "skill_id 必须经 escapeAttr 进属性"
    assert "${escapeHtml(skillIdText)}" in items, "目录里显示的 skill_id 也要转义"
    assert "${skillId}" not in items, "不能再把原始 skillId 直接插进 HTML"

    delegation = _js_function("setupSkillDirectoryDelegation")
    assert "closest('.skill-directory-item')" in delegation
    assert "dataset.skillId" in delegation, "skillId 从 dataset 读回"
    assert "loadSkillFile(skillId, item)" in delegation

    assert ".onclick.toString()" not in INDEX_HTML, (
        "toggleLanguage 不能再从 onclick 字符串里抠 skillId（onclick 已移除）"
    )
    assert "activeSkill.dataset.skillId" in _js_function("toggleLanguage")


def test_legacy_render_markdown_escapes_first():
    """注入点 3：旧 renderMarkdown 之前完全不转义，必须先整体 escapeHtml。"""
    body = _js_function("renderMarkdown")
    assert "return text" not in body, "不能直接对原文 replace"
    assert "escapeHtml(text)" in body, "必须先整体转义"
    assert body.index("escapeHtml(text)") < body.index(".replace(/^### "), (
        "转义必须发生在标题/加粗等替换之前"
    )


MODAL_HELPERS = (
    # helper 名, 文案节点 id, 文案节点 class
    ("showSuccessModal", "successMessage", ".success-message"),
    ("showErrorModal", "errorMessage", ".error-message"),
    ("showConfirmModal", "confirmMessage", ".confirm-message"),
)


def test_modal_helpers_write_text_not_html():
    """注入点 5：弹窗文案走 textContent，`<img src=x onerror=...>` 只会显示成字面量。"""
    assert "innerHTML = message" not in INDEX_HTML, "弹窗入参不能再直塞 innerHTML"
    for name, message_id, _ in MODAL_HELPERS:
        body = _js_function(name)
        assert f"getElementById('{message_id}')" in body, f"{name} 仍要写 #{message_id}"
        assert "messageEl.textContent = message;" in body, (
            f"{name} 必须用 textContent 写入入参，不能再拼 HTML"
        )
        # 直塞 HTML 的写法一律不许回潮：属性赋值（含 outerHTML）、插入、document.write、
        # 片段解析、<br> 拼换行——这几种都能把入参解析成 DOM
        for banned in (
            ".innerHTML",
            ".outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "createContextualFragment",
            "<br>",
        ):
            assert banned not in body, f"{name} 不能用 {banned} 拼 HTML"
        # 标题与按钮行为不变
        assert "textContent = title" in body, f"{name} 的标题仍按纯文本写入"
        assert "style.display = 'flex'" in body, f"{name} 仍要打开弹窗"


def test_modal_message_styles_preserve_newlines():
    """textContent 不解析换行，换行靠 CSS white-space: pre-wrap 保住。"""
    for _, _, selector in MODAL_HELPERS:
        rule = _css_rule(selector)
        assert "white-space: pre-wrap" in rule, f"{selector} 必须保留换行"
