"""提取层 golden 样例与失败归因（阶段 6 后半 / 审计 R15）。

核心样例读取 tests/fixtures/ 落盘夹具，夹具缺失时直接失败，不跳过、不现场生成：
- normal：3 页文字版 PDF（tests/fixtures/normal_text_3page.pdf）；
- no-text：3 页空白扫描件（tests/fixtures/scanned_blank_3page.pdf）；
- headings-only / messy / six-chapter / short-line / tiny-chapter：仍由下方
  reportlab 构造函数现场生成，锁章节数与正文不丢；
- CID 乱码：保持 tests/extractor_samples.py 内联手写最小 PDF（Type0 +
  Identity-H 无 ToUnicode），pdfminer 只能输出 ``(cid:NNNN)``，未单独落盘夹具。

每个用例同时锁住「章节数」与「0 章节时的 reason」，形成回归基线。
"""

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR / "stubs"))
sys.path.insert(0, str(TESTS_DIR.parent / "src"))

import extractor_samples as samples  # noqa: E402
from pdf_to_skills import (  # noqa: E402
    EXTRACT_REASON_GARBLED,
    EXTRACT_REASON_NO_TEXT,
    EXTRACT_REASON_PARSE_ERROR,
    EXTRACT_REASON_UNSTRUCTURED,
    MIN_TEXT_LAYER_CHARS,
    PDF2SkillsPipeline,
    PDFExtractor,
)


def _canvas_pdf(pages):
    """按「每页一个绘制回调」生成 PDF。"""
    import io

    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for draw in pages:
        draw(c)
        c.showPage()
    c.save()
    return buf.getvalue()


def _headings_only_pdf_bytes():
    """文本层只剩标题（典型目录残卷）：6 页各一行 "Chapter N"，没有正文。"""
    def make(n):
        return lambda c: c.drawString(72, 760, f"Chapter {n}")

    return _canvas_pdf([make(n) for n in range(1, 7)])


def _messy_pdf_bytes():
    """章节标题完全不规范但有正文：12 页短句堆叠，靠页范围兜底切分。"""
    def make(offset):
        def draw(c):
            for i in range(12):
                c.drawString(72, 760 - i * 16, f"fragment{offset}-{i} body text without heading")
        return draw

    return _canvas_pdf([make(p) for p in range(12)])


def _write(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _encrypted_pdf_bytes(password="fixture-password"):
    """带打开密码的 PDF：固定密码 + invariant=1，保证每次生成字节一致。"""
    import io

    from reportlab.lib import pdfencrypt
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    encrypt = pdfencrypt.StandardEncryption(
        password, canPrint=0, canModify=0, strength=40
    )
    c = canvas.Canvas(buf, invariant=1, encrypt=encrypt)
    c.drawString(72, 760, "Chapter 1: Encrypted Heading")
    c.showPage()
    c.save()
    return buf.getvalue()


def _chaptered_pdf_bytes(chapter_count, body_lines):
    """chapter_count 章 × body_lines 行正文的标准书（每章一页，标题全规范）。"""
    def make(n):
        def draw(c):
            c.drawString(72, 760, f"Chapter {n}: Heading Number {n}")
            y = 730
            for i in range(body_lines):
                c.drawString(72, y, f"Paragraph {i} body text keeps the reader on the line.")
                y -= 16

        return draw

    return _canvas_pdf([make(n) for n in range(1, chapter_count + 1)])


def _short_line_body_pdf_bytes():
    """正文以短句为主：两页各一条标题 + 40 行 5 字短句（连续短行 > 5）。"""
    def make(n):
        def draw(c):
            c.drawString(72, 760, f"Chapter {n}: Heading")
            y = 730
            for i in range(40):
                c.drawString(72, y, f"短句{i}")
                y -= 16

        return draw

    return _canvas_pdf([make(1), make(2)])


def test_golden_normal_text_pdf(tmp_path):
    extractor = PDFExtractor(_write(tmp_path, "normal.pdf", samples.normal_text_pdf_bytes()))
    chapters = extractor.extract()

    assert len(chapters) == 1, "三章各 18 行，18 < 20 会被短章规则并入前一章，这是既有基线"
    assert extractor.report.reason is None
    assert extractor.report.garbled is False
    assert extractor.report.pages_with_text == 3
    assert extractor.report.quality.cid_ratio == 0.0
    assert extractor.report.dropped_short_chapters == 0


def test_golden_multi_chapter_book_keeps_every_chapter(tmp_path):
    """6 章 × 25 行：章节数不能被合并逻辑砍半。

    回归：旧 ``_merge_small_chapters`` 有一条「< 50 行且下一章相关」分支，
    实际没有任何相关性判断，6 章会被无条件并成 3 章，标题拼成 "A + B"。
    """
    extractor = PDFExtractor(_write(tmp_path, "six.pdf", _chaptered_pdf_bytes(6, 25)))
    chapters = extractor.extract()

    assert [c.title for c in chapters] == [
        f"Chapter {n}: Heading Number {n}" for n in range(1, 7)
    ]
    assert [len(c.content) for c in chapters] == [25] * 6
    assert extractor.report.reason is None


def test_golden_short_line_body_is_kept(tmp_path):
    """连续短行只能压制标题识别，不能连正文一起丢。

    回归：旧实现在连续 6 行短句后整行 ``continue``，一本以短句为主的书
    会变成 0 章节并按 unstructured_text 失败，正文行也一并消失。
    """
    extractor = PDFExtractor(_write(tmp_path, "short-lines.pdf", _short_line_body_pdf_bytes()))
    chapters = extractor.extract()

    assert [len(c.content) for c in chapters] == [40, 40]
    assert extractor.report.reason is None
    assert extractor.report.dropped_short_chapters == 0


def test_golden_scanned_pdf_is_no_text_layer(tmp_path):
    extractor = PDFExtractor(_write(tmp_path, "scanned.pdf", samples.scanned_blank_pdf_bytes()))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.reason == EXTRACT_REASON_NO_TEXT
    assert extractor.report.quality.chars < MIN_TEXT_LAYER_CHARS
    assert extractor.report.pages_with_text == 0


def test_golden_headings_only_pdf_is_unstructured(tmp_path):
    """有文本、没正文结构：必须与「扫描件」分开归因。"""
    extractor = PDFExtractor(_write(tmp_path, "headings.pdf", _headings_only_pdf_bytes()))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.reason == EXTRACT_REASON_UNSTRUCTURED
    assert extractor.report.quality.chars >= MIN_TEXT_LAYER_CHARS
    assert extractor.report.garbled is False
    # 只有标题、零正文的残卷不算「丢弃正文」，所以计数为 0；
    # 有正文但不足 10 行的丢弃看 tiny-chapters 用例。
    assert extractor.report.dropped_short_chapters == 0


def test_golden_tiny_chapters_are_counted_not_silent(tmp_path):
    """3 章各 8 行正文：不足 10 行的章节不进结构，但丢弃数必须留痕。

    这条规则刻意保留：否则只有标题的残卷（headings-only 用例）会被包装成技能。
    已知限制是极短章节的书会 0 章节 + unstructured_text，代价可接受，但丢弃
    必须可见——现在 report / stages['extract'] 里带 dropped_short_chapters。
    """
    extractor = PDFExtractor(_write(tmp_path, "tiny.pdf", _chaptered_pdf_bytes(3, 8)))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.reason == EXTRACT_REASON_UNSTRUCTURED
    assert extractor.report.dropped_short_chapters == 3
    assert extractor.report.as_dict()["dropped_short_chapters"] == 3


def test_golden_messy_headings_pdf_still_splits(tmp_path):
    """标题不规范但有正文：靠页范围兜底切分，不能判失败。"""
    extractor = PDFExtractor(_write(tmp_path, "messy.pdf", _messy_pdf_bytes()))
    chapters = extractor.extract()

    assert len(chapters) == 3
    assert extractor.report.reason is None
    assert extractor.report.quality.cid_ratio == 0.0


def test_golden_cid_pdf_is_garbled(tmp_path):
    extractor = PDFExtractor(_write(tmp_path, "cid.pdf", samples.identity_h_pdf_bytes()))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.reason == EXTRACT_REASON_GARBLED
    assert extractor.report.garbled is True
    # 清洗后没有可读字符，这才是「乱码」而不是「有文本切不出章节」的依据
    assert extractor.report.cleaned_quality is not None
    assert extractor.report.cleaned_quality.chars == 0


def test_truncated_pdf_reports_parse_error(tmp_path):
    """截断 PDF 的解析异常必须归到 parse_error，且不泄漏原始异常文本。"""
    data = samples.normal_text_pdf_bytes()
    extractor = PDFExtractor(_write(tmp_path, "truncated.pdf", data[: len(data) // 2]))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.reason == EXTRACT_REASON_PARSE_ERROR
    assert extractor.report.error, "截断文件应当在 report.error 留痕"
    assert "Unexpected EOF" not in extractor.report.error


def test_non_pdf_input_reports_parse_error(tmp_path):
    """非 PDF 输入（PDFSyntaxError）不能静默 0 章节，必须给出机器可读归因。"""
    extractor = PDFExtractor(_write(tmp_path, "not_a.pdf", b"not a pdf at all"))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.reason == EXTRACT_REASON_PARSE_ERROR
    stage = extractor.report.as_dict()
    assert stage["reason"] == EXTRACT_REASON_PARSE_ERROR
    assert stage["error"]
    assert "No /Root object" not in stage["error"], "原始异常文本不应进入结果"


def test_encrypted_pdf_reports_parse_error(tmp_path):
    """带打开密码的 PDF 必须归到 parse_error，error 只留异常类名。"""
    extractor = PDFExtractor(_write(tmp_path, "encrypted.pdf", _encrypted_pdf_bytes()))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.reason == EXTRACT_REASON_PARSE_ERROR
    assert extractor.report.error == "PDFPasswordIncorrect"
    stage = extractor.report.as_dict()
    assert stage["reason"] == EXTRACT_REASON_PARSE_ERROR
    assert stage["error"] == "PDFPasswordIncorrect"
    assert "pdfminer" not in stage["error"], "不暴露异常模块/原始文本"


def test_golden_report_serializes_into_stage(tmp_path):
    """指标要能进 results['stages']['extract']，否则上层只有章节数可看。"""
    extractor = PDFExtractor(_write(tmp_path, "scanned.pdf", samples.scanned_blank_pdf_bytes()))
    extractor.extract()
    stage = extractor.report.as_dict()

    assert stage["pages_total"] == 3
    assert stage["quality"]["chars"] == 0
    assert stage["reason"] == EXTRACT_REASON_NO_TEXT
    assert "garbled_rules" not in stage


def test_pipeline_stage_carries_quality_and_reason(tmp_path, monkeypatch):
    """流水线把 report 摊进 extract 阶段，reason 只在 0 章节时出现。"""
    import pdf_to_skills

    monkeypatch.setattr(pdf_to_skills, "_get_llm_client", lambda ctx: object())
    pdf_path = _write(tmp_path, "scanned.pdf", samples.scanned_blank_pdf_bytes())

    pipeline = PDF2SkillsPipeline(pdf_path, tmp_path / "out", "zh")
    results = pipeline.run()

    extract_stage = results["stages"]["extract"]
    assert extract_stage["chapters"] == 0
    assert extract_stage["reason"] == EXTRACT_REASON_NO_TEXT
    assert extract_stage["quality"]["chars"] == 0
    assert extract_stage["pages_with_text"] == 0
