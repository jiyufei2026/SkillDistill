"""提取层 golden 样例与失败归因（阶段 6 后半 / 审计 R15）。

样例全部现场生成、不往仓库塞二进制，单份 < 10KB：
- normal / no-text / headings-only / messy：reportlab 绘制（见下方 _*_pdf 构造函数）；
- CID 乱码：tests/extractor_samples.py 的手写最小 PDF（Type0 + Identity-H 无
  ToUnicode），pdfminer 只能输出 ``(cid:NNNN)``。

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


def _normal_pdf_bytes():
    """正常文字版：2 页，各一条标准章节标题 + 18 行正文（两章会被合并成 1 章）。"""
    def make(n):
        def draw(c):
            c.drawString(72, 760, f"Chapter {n}: Deterministic Heading")
            y = 730
            for i in range(1, 19):
                c.drawString(72, y, f"Paragraph {i}: body text for the extraction baseline.")
                y -= 16

        return draw

    return _canvas_pdf([make(n) for n in (1, 2)])


def _no_text_pdf_bytes():
    """扫描版最常见的形态：3 页空白，文本层一个字都没有。"""
    return _canvas_pdf([lambda c: None] * 3)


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


def test_golden_normal_text_pdf(tmp_path):
    extractor = PDFExtractor(_write(tmp_path, "normal.pdf", _normal_pdf_bytes()))
    chapters = extractor.extract()

    assert len(chapters) == 1, "两章各 18 行会被合并逻辑并成一章，这是既有基线"
    assert extractor.report.reason is None
    assert extractor.report.garbled is False
    assert extractor.report.pages_with_text == 2
    assert extractor.report.quality.cid_ratio == 0.0


def test_golden_scanned_pdf_is_no_text_layer(tmp_path):
    extractor = PDFExtractor(_write(tmp_path, "scanned.pdf", _no_text_pdf_bytes()))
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


def test_truncated_pdf_keeps_reason_unattributed(tmp_path):
    """解析异常不做归因：reason 留空，让上层按 no_content 兜底而不是 no_text_layer。"""
    data = _normal_pdf_bytes()
    extractor = PDFExtractor(_write(tmp_path, "truncated.pdf", data[: len(data) // 2]))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.error, "截断文件应当在 report.error 留痕"
    assert extractor.report.reason is None


def test_golden_report_serializes_into_stage(tmp_path):
    """指标要能进 results['stages']['extract']，否则上层只有章节数可看。"""
    extractor = PDFExtractor(_write(tmp_path, "scanned.pdf", _no_text_pdf_bytes()))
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
    pdf_path = _write(tmp_path, "scanned.pdf", _no_text_pdf_bytes())

    pipeline = PDF2SkillsPipeline(pdf_path, tmp_path / "out", "zh")
    results = pipeline.run()

    extract_stage = results["stages"]["extract"]
    assert extract_stage["chapters"] == 0
    assert extract_stage["reason"] == EXTRACT_REASON_NO_TEXT
    assert extract_stage["quality"]["chars"] == 0
    assert extract_stage["pages_with_text"] == 0
