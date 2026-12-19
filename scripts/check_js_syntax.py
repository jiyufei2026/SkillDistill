#!/usr/bin/env python3
"""内联 JS 语法门：抽取 `templates/index.html` 的 `<script>` 块逐个跑 `node --check`。

为什么需要：`tests/test_frontend_init_contract.py` 一类契约测试只做文本断言，
花括号不配对、多写一个 `)` 这类语法错误照样能通过文本断言，但浏览器里整段
脚本都不执行，回归只能靠人肉点页面。本脚本把这一步变成 CI 的硬门。

规则：
- 只检查无 `type` 或 JS 类型的块（text/javascript、application/javascript、
  module、ecmascript 变体）；`application/json`、`application/ld+json`、
  `text/template` 等非 JS 块跳过并打印原因，避免把 JSON 当 JS 误报；
- `type="module"` 的块写成 `.mjs`，其余写 `.js`，让 node 用对应的解析模式；
- 带 `src` 的外链脚本没有内联正文，跳过；
- 拿不到 `node` 直接失败退出（退出码 2），不允许静默放行——CI 的
  ubuntu-latest 自带 node，本地缺失时必须显式报错而不是假绿。

退出码：0 全部通过；1 存在语法错误；2 环境不满足（缺 node / 找不到 HTML）。

用法：
    python3 scripts/check_js_syntax.py
    python3 scripts/check_js_syntax.py --html templates/index.html
"""

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HTML = REPO_ROOT / "templates" / "index.html"

# 归纳为「当 JS 解析」的 type 值；空字符串代表没有 type 属性（HTML5 默认 JS）
JS_TYPES = {
    "",
    "text/javascript",
    "application/javascript",
    "application/x-javascript",
    "text/x-javascript",
    "text/ecmascript",
    "application/ecmascript",
    "text/x-ecmascript",
    "application/x-ecmascript",
    "module",
}

SCRIPT_RE = re.compile(
    r"<script(?P<attrs>\s[^>]*)?>(?P<body>.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
TYPE_RE = re.compile(r"""\btype\s*=\s*(?P<quote>["']?)(?P<value>[^"'\s>]*)""", re.IGNORECASE)
SRC_RE = re.compile(r"""\bsrc\s*=\s*(?P<quote>["']?)""", re.IGNORECASE)
NODE_LINE_RE = re.compile(r"^(?P<file>\S*inline_\d+\.m?js):(?P<line>\d+)$", re.MULTILINE)


class Block:
    """一个内联脚本块。"""

    def __init__(self, index, attrs, body, start_line, script_type, has_src):
        self.index = index
        self.attrs = attrs
        self.body = body
        self.start_line = start_line  # 正文首行在 HTML 中的行号（1 起）
        self.script_type = script_type
        self.has_src = has_src

    @property
    def suffix(self):
        return ".mjs" if self.script_type == "module" else ".js"

    def label(self, html_name="index.html"):
        return (
            f"inline_{self.index}{self.suffix}"
            f"（{html_name} 第 {self.start_line} 行起，type={self.script_type or '无'}）"
        )


def extract_blocks(html):
    """返回 (待检查块, 跳过原因列表)。"""
    blocks, skipped = [], []
    for idx, match in enumerate(SCRIPT_RE.finditer(html), start=1):
        attrs = match.group("attrs") or ""
        type_match = TYPE_RE.search(attrs)
        script_type = (type_match.group("value") if type_match else "").strip().lower()
        # 行号按正文起点计：match.start("body") 之前有多少个换行
        start_line = html.count("\n", 0, match.start("body")) + 1
        has_src = bool(SRC_RE.search(attrs))
        block = Block(idx, attrs, match.group("body"), start_line, script_type, has_src)

        if script_type not in JS_TYPES:
            skipped.append((block, f"type={script_type} 非 JS 类型"))
            continue
        if has_src:
            skipped.append((block, "外链脚本（有 src），无内联正文"))
            continue
        if not block.body.strip():
            skipped.append((block, "空块"))
            continue
        blocks.append(block)
    return blocks, skipped


def check_block(node, block, work_dir, html_name):
    """对单个块跑 node --check，返回 (成功?, 输出)。"""
    js_path = Path(work_dir) / f"inline_{block.index}{block.suffix}"
    js_path.write_text(block.body, encoding="utf-8")

    result = subprocess.run(
        [node, "--check", str(js_path)],
        capture_output=True,
        text=True,
    )
    output = (result.stdout + result.stderr).strip()
    if result.returncode == 0:
        return True, output

    # node 报的是临时文件行号，换算回 HTML 行号便于定位
    def _with_html_line(match):
        html_line = block.start_line + int(match.group("line")) - 1
        return f"{match.group('file')}:{match.group('line')}（≈ {html_name} 第 {html_line} 行）"

    return False, NODE_LINE_RE.sub(_with_html_line, output)


def main():
    parser = argparse.ArgumentParser(description="检查 templates/index.html 内联 JS 的语法")
    parser.add_argument("--html", default=str(DEFAULT_HTML), help="待检查的 HTML 文件")
    args = parser.parse_args()

    html_path = Path(args.html).resolve()
    if not html_path.is_file():
        print(f"[check_js_syntax] 找不到 HTML 文件：{html_path}", file=sys.stderr)
        return 2

    node = shutil.which("node")
    if not node:
        print(
            "[check_js_syntax] 未找到 node，无法执行 JS 语法检查。\n"
            "  请安装 Node.js（CI 的 ubuntu-latest 自带），本脚本不会在缺少 node 时放行。",
            file=sys.stderr,
        )
        return 2

    node_version = subprocess.run(
        [node, "--version"], capture_output=True, text=True
    ).stdout.strip()
    html = html_path.read_text(encoding="utf-8")
    blocks, skipped = extract_blocks(html)

    if not blocks:
        print(f"[check_js_syntax] {html_path.name} 中没有可检查的内联 JS 块。", file=sys.stderr)
        return 1

    print(f"[check_js_syntax] node {node_version}，待检查 {len(blocks)} 个内联 JS 块：", flush=True)

    html_name = html_path.name
    failures = []
    with tempfile.TemporaryDirectory(prefix="js-syntax-") as work_dir:
        for block in blocks:
            ok, output = check_block(node, block, work_dir, html_name)
            if ok:
                print(f"  OK   {block.label(html_name)}", flush=True)
            else:
                print(f"  FAIL {block.label(html_name)}", flush=True)
                print(output, flush=True)
                failures.append(block)

    for block, reason in skipped:
        print(f"  跳过 {block.label(html_name)}：{reason}", flush=True)

    if failures:
        print(
            f"\n[check_js_syntax] {len(failures)} 个内联 JS 块存在语法错误，浏览器会整段不执行，请修复后重试。",
            file=sys.stderr,
        )
        return 1

    print(f"[check_js_syntax] 全部通过（{len(blocks)} 个块，node {node_version}）。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
