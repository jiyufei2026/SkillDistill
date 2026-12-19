"""提取层文本质量指标（阶段 6 后半 / 审计 R15）：阈值契约与规则命中。

只测纯函数 ``measure_text_quality`` / ``detect_garbled_rules``：阈值用构造字符串
直接命中，不依赖真实 PDF。golden 样例与失败归因用例见 test_extractor_golden.py。
"""

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR / "stubs"))
sys.path.insert(0, str(TESTS_DIR.parent / "src"))

from pdf_to_skills import (  # noqa: E402
    GARBLED_CID_RATIO,
    GARBLED_LINE_SAMPLE_MIN,
    GARBLED_PRINTABLE_RATIO,
    GARBLED_REPLACEMENT_RATIO,
    GARBLED_SINGLE_CHAR_LINE_RATIO,
    MIN_TEXT_LAYER_CHARS,
    detect_garbled_rules,
    measure_text_quality,
)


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
