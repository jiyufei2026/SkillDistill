"""提取层文本质量指标（阶段 6 后半 / 审计 R15）：阈值契约与规则命中。

只测纯函数 ``measure_text_quality`` / ``detect_garbled_rules``：阈值用构造字符串
直接命中，不依赖真实 PDF。golden 样例与失败归因用例见 test_extractor_golden.py。
"""

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR / "stubs"))
sys.path.insert(0, str(TESTS_DIR.parent / "src"))

import extractor_samples as samples  # noqa: E402
from pdf_to_skills import (  # noqa: E402
    EXTRACT_REASON_GARBLED,
    GARBLED_CID_RATIO,
    GARBLED_LINE_SAMPLE_MIN,
    GARBLED_PRINTABLE_RATIO,
    GARBLED_REPLACEMENT_RATIO,
    GARBLED_SINGLE_CHAR_LINE_RATIO,
    MIN_TEXT_LAYER_CHARS,
    PDFExtractor,
    detect_garbled_rules,
    measure_text_quality,
)


def _write(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_thresholds_are_documented_values():
    """阈值本身是被测试锁定的契约，改动必须同步用例与注释。"""
    assert GARBLED_CID_RATIO == 0.05
    assert GARBLED_REPLACEMENT_RATIO == 0.02
    assert GARBLED_PRINTABLE_RATIO == 0.85
    assert GARBLED_SINGLE_CHAR_LINE_RATIO == 0.5
    assert GARBLED_LINE_SAMPLE_MIN == 5
    assert MIN_TEXT_LAYER_CHARS == 20


def test_normal_text_triggers_no_rule():
    quality = measure_text_quality("第一章 定价策略\n利润等于收入减去成本。\n用锚点解释涨价。")
    assert quality.printable_ratio == 1.0
    assert quality.cid_ratio == 0.0
    assert quality.replacement_ratio == 0.0
    assert detect_garbled_rules(quality) == []


def test_cid_ratio_hits_threshold():
    """全篇 (cid:n)：CID 占用比例 = 1.0，必须判定乱码并带上数值。"""
    quality = measure_text_quality("(cid:12345)(cid:12345)(cid:12345)(cid:12345)")
    assert quality.cid_ratio == 1.0
    assert detect_garbled_rules(quality) == [f"cid_ratio=1.00>={GARBLED_CID_RATIO}"]


def test_replacement_ratio_hits_threshold():
    quality = measure_text_quality("正常文本" * 10 + "\ufffd" * 2)
    assert quality.replacement_ratio >= GARBLED_REPLACEMENT_RATIO
    assert any(
        rule.startswith("replacement_ratio") for rule in detect_garbled_rules(quality)
    )


def test_printable_ratio_hits_threshold():
    quality = measure_text_quality("ok" + "\x00" * 20)
    assert quality.printable_ratio < GARBLED_PRINTABLE_RATIO
    assert detect_garbled_rules(quality) == [
        f"printable_ratio=0.09<{GARBLED_PRINTABLE_RATIO}"
    ]


def test_cid_ratio_near_miss_pair():
    """阈值两侧各取一点：0.048 不报、0.060 报（不是用饱和值 1.0 碰运气）。"""
    below = measure_text_quality("(cid:1)(cid:1)" + "正" * 280)
    above = measure_text_quality("(cid:1)(cid:1)" + "正" * 220)
    assert below.cid_ratio < GARBLED_CID_RATIO <= above.cid_ratio
    assert detect_garbled_rules(below) == []
    assert any(rule.startswith("cid_ratio") for rule in detect_garbled_rules(above))


def test_replacement_ratio_near_miss_pair():
    """0.019 不报、0.021 报。"""
    below = measure_text_quality("正" * 981 + "\ufffd" * 19)
    above = measure_text_quality("正" * 979 + "\ufffd" * 21)
    assert below.replacement_ratio < GARBLED_REPLACEMENT_RATIO <= above.replacement_ratio
    assert detect_garbled_rules(below) == []
    assert any(
        rule.startswith("replacement_ratio") for rule in detect_garbled_rules(above)
    )


def test_printable_ratio_near_miss_pair():
    """0.849 报、0.851 不报（阈值是上界，方向与其它三条相反）。"""
    below = measure_text_quality("abc" * 283 + "\x00" * 151)        # 849/1000
    above = measure_text_quality("abc" * 283 + "de" + "\x00" * 149)  # 851/1000
    assert below.printable_ratio < GARBLED_PRINTABLE_RATIO <= above.printable_ratio
    assert detect_garbled_rules(below) == [f"printable_ratio=0.85<{GARBLED_PRINTABLE_RATIO}"]
    assert detect_garbled_rules(above) == []


def test_single_char_line_ratio_near_miss_pair():
    """单字符行 0.485 不追加该规则、0.505 追加（同时有 CID 佐证）。"""
    def build(single_count):
        lines = ["(cid:1)(cid:1)"]                     # 14 字符，保证 cid_ratio 过线
        lines += ["甲"] * single_count
        lines += ["甲乙"] * (100 - single_count)
        return measure_text_quality("\n".join(lines))

    below, above = build(49), build(51)
    assert below.single_char_line_ratio < GARBLED_SINGLE_CHAR_LINE_RATIO
    assert above.single_char_line_ratio >= GARBLED_SINGLE_CHAR_LINE_RATIO
    assert not any(
        rule.startswith("single_char_line_ratio") for rule in detect_garbled_rules(below)
    )
    assert any(
        rule.startswith("single_char_line_ratio") for rule in detect_garbled_rules(above)
    )


def test_single_char_lines_alone_are_not_garbled():
    """竖排/旋转排版会一字一行：printable 与 cid 都干净时不据此判乱码。

    这是刻意保留的限制：宁可让竖排书落到 unstructured_text，
    也不能因为单字符行就整本放弃（那样连标题检测都没机会跑）。
    """
    quality = measure_text_quality("\n".join(["甲"] * 40))
    assert quality.single_char_line_ratio == 1.0
    assert quality.printable_ratio == 1.0
    assert quality.cid_ratio == 0.0
    assert detect_garbled_rules(quality) == []


def test_single_char_line_ratio_needs_enough_lines():
    """行数不足 GARBLED_LINE_SAMPLE_MIN 时不追加该规则，避免碎片误杀。"""
    quality = measure_text_quality("(cid:1)(cid:1)\n一\n二\n三")
    assert quality.lines < GARBLED_LINE_SAMPLE_MIN
    assert not any(
        rule.startswith("single_char_line_ratio") for rule in detect_garbled_rules(quality)
    )


def test_partial_cid_book_keeps_real_titles(tmp_path):
    """阻塞回归：少量未知字形不等于放弃结构，真实章节标题必须保住。

    评审实测的样本形态：正文可读、`Chapter N` 标题完好、每页十几个缺映射字形
    （cid_ratio 约 6%）。修复前这里会退化成 1 个 `Section 1 (Pages ...)`。
    """
    extractor = PDFExtractor(
        _write(tmp_path, "partial-cid.pdf", samples.partial_cid_book_pdf_bytes())
    )
    chapters = extractor.extract()

    assert extractor.report.garbled is True, "少量未知字形仍应被指标捕捉到"
    assert GARBLED_CID_RATIO <= extractor.report.quality.cid_ratio < 0.15
    assert [c.title for c in chapters] == [
        "Chapter 1: Real Heading",
        "Chapter 2: Real Heading",
        "Chapter 3: Real Heading",
    ]
    assert extractor.report.reason is None
    assert "(cid:" not in " ".join(chapters[0].content)


def test_partial_replacement_book_keeps_real_titles(tmp_path):
    """同样的回归：少量 U+FFFD 命中 replacement 规则后仍保留真实标题。"""
    extractor = PDFExtractor(
        _write(tmp_path, "partial-fffd.pdf", samples.partial_replacement_book_pdf_bytes())
    )
    chapters = extractor.extract()

    assert extractor.report.garbled is True
    assert extractor.report.quality.replacement_ratio >= GARBLED_REPLACEMENT_RATIO
    assert [c.title for c in chapters] == [
        "Chapter 1: Real Heading",
        "Chapter 2: Real Heading",
        "Chapter 3: Real Heading",
    ]
    assert extractor.report.reason is None


def test_fully_garbled_pdf_is_garbled_text(tmp_path):
    """全乱码（清洗后无有效文本）必须归到 garbled_text，不能变成 no_skills。"""
    extractor = PDFExtractor(_write(tmp_path, "all-fffd.pdf", samples.fully_garbled_pdf_bytes()))
    chapters = extractor.extract()

    assert chapters == []
    assert extractor.report.reason == EXTRACT_REASON_GARBLED
    assert extractor.report.cleaned_quality is not None
    assert extractor.report.cleaned_quality.printable_ratio < GARBLED_PRINTABLE_RATIO
