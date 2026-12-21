"""提取层测试样例：优先读取 tests/fixtures/ 落盘夹具，缺失时现场生成回退。

夹具（随仓库提交）：
- ``normal_text_3page.pdf``：3 页正常文字版；
- ``scanned_blank_3page.pdf``：3 页空白扫描件；
- ``sample.epub``：EPUB 拒绝用例。

CID 乱码样例仍在下方内联构造；``tests/fixtures/generate_fixtures.py`` 可重新
生成上述夹具，生成器同时保留为夹具缺失时的可选回退。三种字体对应三类文本层故障：
- /F1：Type0 + Identity-H、无 ToUnicode → pdfminer 只能输出 ``(cid:NNNN)``；
- /F2：Helvetica，正常可读文本；
- /F3：Type0 + Identity-H + ToUnicode 指向 U+FFFD，模拟编码表损坏。

生成方式：xref 偏移按对象写入顺序现算，内容流是裸 ``BT ... Tj ET``，
不压缩、不加密、不依赖第三方库。
"""

import io
import zipfile
from pathlib import Path

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _read_fixture(name):
    """读取落盘夹具；文件不存在返回 None，由调用方走生成回退。"""
    path = FIXTURES_DIR / name
    return path.read_bytes() if path.is_file() else None

# U+FFFD 的 ToUnicode 映射（让 /F3 的字形解码成替换字符）
_TO_UNICODE_FFFD = b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /Adobe-Identity-UCS def
/CMapType 2 def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
3 beginbfchar
<4E00> <FFFD>
<4E8C> <FFFD>
<4E09> <FFFD>
endbfchar
endcmap
CMapName currentdict /CMap defineresource pop
end
end"""


def raw_pdf_bytes(page_streams):
    """把每页的内容流拼成最小 PDF；页对象与内容流对象从 8 号开始两两递增。"""
    objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        3: (
            b"<< /Type /Font /Subtype /Type0 /BaseFont /SimSun /Encoding /Identity-H "
            b"/DescendantFonts [4 0 R] >>"
        ),
        4: (
            b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /SimSun "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
            b"/DW 1000 >>"
        ),
        5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        6: (
            b"<< /Type /Font /Subtype /Type0 /BaseFont /BadCMap /Encoding /Identity-H "
            b"/DescendantFonts [4 0 R] /ToUnicode 7 0 R >>"
        ),
        7: (
            b"<< /Length %d >>\nstream\n" % len(_TO_UNICODE_FFFD)
            + _TO_UNICODE_FFFD
            + b"\nendstream"
        ),
    }
    page_ids = []
    next_id = 8
    for content in page_streams:
        page_id, content_id = next_id, next_id + 1
        next_id += 2
        page_ids.append(page_id)
        objs[content_id] = (
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"
        )
        objs[page_id] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R /F2 5 0 R /F3 6 0 R >> >> "
            b"/Contents %d 0 R >>" % content_id
        )
    kids = b" ".join(b"%d 0 R" % pid for pid in page_ids)
    objs[2] = b"<< /Type /Pages /Kids [" + kids + b"] /Count %d >>" % len(page_ids)

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = {}
    for num in sorted(objs):
        offsets[num] = out.tell()
        out.write(b"%d 0 obj\n" % num + objs[num] + b"\nendobj\n")
    xref_pos = out.tell()
    size = max(objs) + 1
    out.write(b"xref\n0 %d\n" % size)
    out.write(b"0000000000 65535 f \n")
    for num in range(1, size):
        if num in offsets:
            out.write(b"%010d 00000 n \n" % offsets[num])
        else:
            out.write(b"0000000000 65535 f \n")
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref_pos)
    )
    return out.getvalue()


def readable(text, y, x=72, size=9):
    """一行可读文本（/F2）。"""
    return b"BT /F2 %d Tf %d %d Td (%s) Tj ET" % (size, x, y, text.encode())


def cid_run(gids, y, x=72):
    """一段未知字形（/F1），提取结果就是 (cid:NNNN)。"""
    return b"BT /F1 12 Tf %d %d Td <%s> Tj ET" % (x, y, gids)


def fffd_run(count, y, x=72):
    """一段解码成 U+FFFD 的字形（/F3）。"""
    return b"BT /F3 12 Tf %d %d Td <" % (x, y) + b"4E00 " * count + b"> Tj ET"


def identity_h_pdf_bytes():
    """全篇 CID：两页各 5 个未知字形，清洗后一个字都不剩。"""
    return raw_pdf_bytes([
        cid_run(b"4E00 4E8C 4E09 56DB 4E94", 720),
        cid_run(b"516D 4E03 516B 4E5D 5341", 720),
    ])


def build_normal_text_pdf_bytes():
    """正常文字版：3 页，各一条标准章节标题 + 18 行正文（三章会被合并成 1 章）。"""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for n in (1, 2, 3):
        c.drawString(72, 760, f"Chapter {n}: Deterministic Heading")
        y = 730
        for i in range(1, 19):
            c.drawString(72, y, f"Paragraph {i}: body text for the extraction baseline.")
            y -= 16
        c.showPage()
    c.save()
    return buf.getvalue()


def normal_text_pdf_bytes():
    """读取 3 页文字版夹具，缺失时回退现场生成。"""
    return _read_fixture("normal_text_3page.pdf") or build_normal_text_pdf_bytes()


def build_scanned_blank_pdf_bytes():
    """扫描版最常见的形态：3 页空白，文本层一个字都没有。"""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for _ in range(3):
        c.showPage()
    c.save()
    return buf.getvalue()


def scanned_blank_pdf_bytes():
    """读取 3 页空白扫描件夹具，缺失时回退现场生成。"""
    return _read_fixture("scanned_blank_3page.pdf") or build_scanned_blank_pdf_bytes()


def build_epub_bytes():
    """最小合法 EPUB 包（ZIP），用于 /api/upload 的 400 拒绝用例。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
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
            "OEBPS/content.opf",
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
            "OEBPS/chapter1.xhtml",
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml">\n'
            "<head><title>Chapter 1</title></head>\n"
            "<body><h1>Chapter 1</h1><p>Fixture EPUB body text.</p></body>\n"
            "</html>\n",
        )
    return buf.getvalue()


def epub_bytes():
    """读取 EPUB 夹具，缺失时回退现场生成。"""
    return _read_fixture("sample.epub") or build_epub_bytes()


def partial_cid_book_pdf_bytes():
    """正文可读、标题完好，只有少量未知字形（每页 16 个，约 6% 字符占比）。"""
    pages = []
    for n in (1, 2, 3):
        parts = [readable(f"Chapter {n}: Real Heading", 775)]
        for i in range(60):
            parts.append(
                readable(f"Paragraph {i} body text keeps the reader on the line.", 755 - i * 11)
            )
        parts.append(cid_run(b"4E00 4E8C 4E09 56DB 4E94 516D 4E03 516B " * 2, 20, x=300))
        pages.append(b"\n".join(parts))
    return raw_pdf_bytes(pages)


def partial_replacement_book_pdf_bytes():
    """正文可读、标题完好，只有少量 U+FFFD（每页 90 个，约 3% 字符占比）。"""
    pages = []
    for n in (1, 2, 3):
        parts = [readable(f"Chapter {n}: Real Heading", 775)]
        for i in range(60):
            parts.append(
                readable(f"Paragraph {i} body text keeps the reader on the line.", 755 - i * 11)
            )
        parts.append(fffd_run(90, 20))
        pages.append(b"\n".join(parts))
    return raw_pdf_bytes(pages)


def fully_garbled_pdf_bytes():
    """整本都是替换字符：两页各 120 个 U+FFFD，没有任何可读内容。"""
    return raw_pdf_bytes([fffd_run(120, 700), fffd_run(120, 700)])
