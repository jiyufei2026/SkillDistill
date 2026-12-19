"""`scripts/check_js_syntax.py` 的回归测试（评审 B3）。

脚本自己也是门禁的一部分：它静默放过（未闭合标签被丢弃、`type` 带参数被当成
非 JS 跳过）就等于门根本不存在。这里用 importlib 直接装载脚本，覆盖四类行为：
跳过规则、行号映射、缺依赖的退出码、开始/结束标签对账。
"""

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_js_syntax.py"

BROKEN_JS_HTML = """<!doctype html>
<html>
<body>
<script>
var ok = 1;
var broken = ;
</script>
</body>
</html>
"""

UNCLOSED_HTML = """<!doctype html>
<html>
<body>
<script>var a = 1;</script>
<script>var b = 2;
</body>
</html>
"""


def _load_script():
    spec = importlib.util.spec_from_file_location("check_js_syntax", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_js = _load_script()


def _run_main(monkeypatch, html_path):
    monkeypatch.setattr(sys, "argv", ["check_js_syntax.py", "--html", str(html_path)])
    return check_js.main()


def test_skips_json_template_external_and_empty(tmp_path):
    """JSON / 模板块 / 外链 / 空块都不该送去 node，只留真正的内联 JS。"""
    html = """<script type="application/json">{"a": 1}</script>
<script type="text/template"><div>{{x}}</div></script>
<script src="/static/app.js"></script>
<script>
</script>
<script>function ok(){ return 1; }</script>
"""
    path = tmp_path / "index.html"
    path.write_text(html, encoding="utf-8")

    blocks, skipped = check_js.extract_blocks(path.read_text(encoding="utf-8"))

    assert len(blocks) == 1
    assert len(skipped) == 4
    reasons = " ".join(reason for _, reason in skipped)
    assert "application/json" in reasons
    assert "text/template" in reasons
    assert "外链" in reasons
    assert "空块" in reasons


def test_type_with_charset_is_treated_as_js(tmp_path):
    """`type="text/javascript; charset=utf-8"` 按分号前主体判定，不能当非 JS 跳过。"""
    html = '<script type="text/javascript; charset=utf-8">var a = 1;</script>\n'

    blocks, skipped = check_js.extract_blocks(html)

    assert len(blocks) == 1, f"带参数的 type 被跳过了：{skipped}"
    assert blocks[0].script_type == "text/javascript"
    assert blocks[0].suffix == ".js"


def test_case_insensitive_and_attribute_order():
    """标签名/type 大小写、属性顺序都不影响判定；`data-src` 不算外链。"""
    html = (
        '<SCRIPT ID="x" TYPE="APPLICATION/JAVASCRIPT">var a = 1;</SCRIPT>\n'
        '<script data-src="/static/app.js">var b = 2;</script>\n'
    )

    blocks, skipped = check_js.extract_blocks(html)

    assert len(blocks) == 2, f"应识别出 2 个 JS 块，实际跳过：{skipped}"
    assert blocks[0].script_type == "application/javascript"
    assert blocks[0].has_src is False
    assert blocks[1].has_src is False, "data-src 不是 src，不能当成外链跳过"


def test_unclosed_script_fails_instead_of_silently_passing(monkeypatch, tmp_path, capsys):
    """前一个块正常、后一个缺 `</script>` 时必须失败并报出位置，不能全部通过。"""
    path = tmp_path / "index.html"
    path.write_text(UNCLOSED_HTML, encoding="utf-8")

    code = _run_main(monkeypatch, path)

    err = capsys.readouterr().err
    assert code == 1
    assert "第 5 行" in err, f"未报出未闭合标签的行号：{err}"
    assert "缺少 </script>" in err


def test_syntax_error_line_is_mapped_back_to_html(monkeypatch, tmp_path, capsys):
    """node 报的是临时 .js 行号，必须换算成 index.html 的行号。"""
    path = tmp_path / "index.html"
    path.write_text(BROKEN_JS_HTML, encoding="utf-8")
    expected_line = BROKEN_JS_HTML.splitlines().index("var broken = ;") + 1

    code = _run_main(monkeypatch, path)

    out = capsys.readouterr().out
    assert code == 1
    assert f"第 {expected_line} 行" in out, f"行号没有换算回 HTML：{out}"
    assert "SyntaxError" in out


def test_missing_node_exits_2(monkeypatch, tmp_path, capsys):
    """缺 node 不许静默放行，退出码必须是 2。"""
    path = tmp_path / "index.html"
    path.write_text("<script>var a = 1;</script>\n", encoding="utf-8")
    monkeypatch.setattr(check_js.shutil, "which", lambda _name: None)

    code = _run_main(monkeypatch, path)

    assert code == 2
    assert "未找到 node" in capsys.readouterr().err


def test_missing_html_exits_2(monkeypatch, tmp_path, capsys):
    code = _run_main(monkeypatch, tmp_path / "nope.html")

    assert code == 2
    assert "找不到 HTML 文件" in capsys.readouterr().err


def test_repo_template_passes(monkeypatch, capsys):
    """仓库里的 templates/index.html 必须能过门（默认路径，端到端一次）。"""
    monkeypatch.setattr(sys, "argv", ["check_js_syntax.py"])

    code = check_js.main()

    assert code == 0, capsys.readouterr().err
