"""重新生成 tests/fixtures/ 下的二进制与录制响应夹具。

夹具默认随仓库提交，测试直接读取；本脚本是可选的生成/回退入口。
用法：python3 tests/fixtures/generate_fixtures.py
"""

import io
import json
import zipfile
from pathlib import Path

FIXTURES_DIR = Path(__file__).resolve().parent

DENSITY_RESPONSE = {
    "results": [
        {
            "index": 0,
            "density_score": 88,
            "key_concepts": ["定价锚点", "价值感知"],
            "trigger_scenarios": ["给新产品定价时"],
        }
    ]
}

SKILL_RESPONSE = {
    "skill_id": "pricing-anchors",
    "name": "价格锚点",
    "description": "当需要为新产品定价时使用。",
    "use_when": ["给新产品定价时"],
    "core_principle": "价值先于价格。",
    "how_to_execute": "1. 找锚点\n2. 定区间",
    "frameworks": [],
    "decision_rules": [],
    "mental_models": [],
    "common_pitfalls": ["只对比成本"],
    "examples": ["把高价套餐放最左"],
}

BOOK_METADATA_RESPONSE = {
    "slug": "pricing-anchors",
    "description": "定价策略速查",
    "category": "marketing",
    "scenarios": ["给新产品定价时"],
}

LLM_RESPONSES = {
    "note": "阶段 1 录制/伪造的 LLM 响应：离线固定值，非真实模型调用",
    "density_batch": json.dumps(DENSITY_RESPONSE, ensure_ascii=False),
    "skill_generation": json.dumps(SKILL_RESPONSE, ensure_ascii=False),
    "book_metadata": json.dumps(BOOK_METADATA_RESPONSE, ensure_ascii=False),
}


def build_normal_text_pdf_bytes():
    """正常文字版：3 页，各一条标准章节标题 + 18 行正文（三章会被合并成 1 章）。"""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, invariant=1)
    for n in (1, 2, 3):
        c.drawString(72, 760, f"Chapter {n}: Deterministic Heading")
        y = 730
        for i in range(1, 19):
            c.drawString(72, y, f"Paragraph {i}: body text for the extraction baseline.")
            y -= 16
        c.showPage()
    c.save()
    return buf.getvalue()


def build_scanned_blank_pdf_bytes():
    """扫描版最常见的形态：3 页空白，文本层一个字都没有。"""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, invariant=1)
    for _ in range(3):
        c.showPage()
    c.save()
    return buf.getvalue()


def _zip_info(name):
    """固定时间戳与属性，保证同一份脚本每次生成的 ZIP 字节一致。"""
    info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_STORED
    info.create_system = 3
    info.extra = b""
    return info


def build_epub_bytes():
    """最小合法 EPUB 包（ZIP），用于 /api/upload 的 400 拒绝用例。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(_zip_info("mimetype"), "application/epub+zip")
        zf.writestr(
            _zip_info("META-INF/container.xml"),
            '<?xml version="1.0"?>\n'
            '<container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            "  <rootfiles>\n"
            '    <rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/>\n'
            "  </rootfiles>\n"
            "</container>\n",
        )
        zf.writestr(
            _zip_info("OEBPS/content.opf"),
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            "    <dc:title>Fixture EPUB</dc:title>\n"
            "    <dc:language>en</dc:language>\n"
            "  </metadata>\n"
            '  <manifest><item id="c1" href="chapter1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>\n'
            '  <spine><itemref idref="c1"/></spine>\n'
            "</package>\n",
        )
        zf.writestr(
            _zip_info("OEBPS/chapter1.xhtml"),
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml">\n'
            "<head><title>Chapter 1</title></head>\n"
            "<body><h1>Chapter 1</h1><p>Fixture EPUB body text.</p></body>\n"
            "</html>\n",
        )
    return buf.getvalue()


def build_outputs():
    """返回 {文件名: 字节内容}。"""
    return {
        "normal_text_3page.pdf": build_normal_text_pdf_bytes(),
        "scanned_blank_3page.pdf": build_scanned_blank_pdf_bytes(),
        "sample.epub": build_epub_bytes(),
        "llm_responses.json": (
            json.dumps(LLM_RESPONSES, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8"),
    }


def main():
    for name, data in build_outputs().items():
        path = FIXTURES_DIR / name
        path.write_bytes(data)
        print(f"wrote {path.relative_to(FIXTURES_DIR.parent.parent)} ({len(data)} bytes)")


if __name__ == "__main__":
    main()
