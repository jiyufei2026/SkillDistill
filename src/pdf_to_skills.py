"""
PDF to Skills - Unified Processing Module

This module provides a simplified pipeline for converting PDF books to Claude Code Skills.
It integrates semantic density analysis, knowledge fusion, and standard skill generation.

Features:
1. PDF text extraction (using pdfplumber)
2. Semantic density scoring (using LLM)
3. Knowledge fusion (merging similar chapters)
4. Standard Skill generation (YAML frontmatter + Markdown)
5. Standard file structure (skill-name/SKILL.md)
"""

import os
import re
import json
import uuid
import time
import logging
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple, Optional
from dataclasses import dataclass, field
from collections import defaultdict

import yaml

# PDF processing
import pdfplumber

# LLM integration
from coze_coding_dev_sdk import LLMClient

# LLM 输出去围栏/截断修复与模型配置集中在 src/llm 下
from llm.config import resolve_model_name
from llm.json_output import parse_json_block


def _get_llm_client(ctx):
    """Get LLM client - either Coze or local (DeepSeek etc.)."""
    import os
    if os.getenv("USE_LOCAL_LLM", "false").lower() == "true":
        from llm.local_llm import LocalLLMClient
        return LocalLLMClient(ctx=ctx)
    return LLMClient(ctx=ctx)
from coze_coding_utils.runtime_ctx.context import Context
from langchain_core.messages import SystemMessage, HumanMessage

# Safe logging to prevent BrokenPipeError when running as background process
logger = logging.getLogger('pdf2skills')

def safe_log(msg: str):
    """Safe logging function that won't crash on BrokenPipeError."""
    try:
        logger.info(msg)
    except (BrokenPipeError, OSError):
        pass
    except Exception:
        pass


class SkillGenerationError(RuntimeError):
    """生成阶段完全无法产出内容（不可降级，由上层按失败处理）。"""


def utc_now_iso() -> str:
    """运行时生成 UTC ISO8601 时间戳（秒级），替代写死的时间。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _response_text(response) -> str:
    """把 LLM 返回内容统一成字符串（兼容 str / 多模态 list / 其他对象）。"""
    content = getattr(response, 'content', response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if content and isinstance(content[0], str):
            return " ".join(content)
        return " ".join(
            item.get("text", "") for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return str(content)


# ============================================================================
# Data Structures
# ============================================================================

@dataclass
class Chapter:
    """Represents a chapter extracted from PDF."""
    title: str
    content: List[str]
    page: int
    density_score: float = 0.0
    key_concepts: List[str] = None
    trigger_scenarios: List[str] = None

    def __post_init__(self):
        if self.key_concepts is None:
            self.key_concepts = []
        if self.trigger_scenarios is None:
            self.trigger_scenarios = []

    @property
    def text(self) -> str:
        """Get full chapter text."""
        return ' '.join(self.content[:50])  # First 50 lines for context


@dataclass
class Skill:
    """Represents a generated skill."""
    skill_id: str
    name: str
    description: str
    use_when: List[str]
    core_principle: str
    how_to_execute: str
    common_pitfalls: List[str]
    examples: List[str]
    frameworks: List[str]        # Named frameworks from the book
    decision_rules: List[str]    # Actionable decision rules
    mental_models: List[str]     # Underlying mental models
    source_chapters: List[str]
    degraded: bool = False               # LLM 输出不可用、回退模板时为 True
    degradation_reason: Optional[str] = None  # 可检索的降级原因

    def frontmatter(self) -> str:
        """序列化 YAML frontmatter。

        交给 yaml.safe_dump 做真正的序列化：description 里出现冒号、引号、
        换行或 `#` 时也不会产出非法 YAML。width 放大以禁用折行，避免中文
        被按宽度折断后多出空格。
        """
        payload: Dict[str, object] = {
            'name': self.name,
            'description': self.description,
        }
        if self.degraded:
            payload['metadata'] = {
                'degraded': True,
                'degraded_reason': self.degradation_reason or 'unknown',
            }
        return yaml.safe_dump(
            payload, allow_unicode=True, sort_keys=False, width=10 ** 9
        ).strip()

    def to_markdown(self) -> str:
        """Convert skill to standard Markdown format (Chinese)."""
        content = f"""---
{self.frontmatter()}
---

# {self.name}

{self.description}

## 什么时候用
"""

        for scenario in self.use_when:
            content += f"- {scenario}\n"

        content += f"""
## 核心原则

{self.core_principle}

## 执行步骤

"""
        # Handle how_to_execute: could be a string or a list
        if isinstance(self.how_to_execute, list):
            for i, step in enumerate(self.how_to_execute, 1):
                content += f"{i}. {step}\n"
        else:
            # It's a string - try to split into numbered steps
            import re
            step_text = str(self.how_to_execute).strip()
            # Check if it has numbered steps like "1. xxx 2. yyy"
            if re.search(r'\d+\.', step_text):
                # Split by numbered pattern
                steps = re.split(r'\d+\.\s*', step_text)
                steps = [s.strip() for s in steps if s.strip()]
                for i, step in enumerate(steps, 1):
                    content += f"{i}. {step}\n"
            else:
                content += f"{step_text}\n"

        content += """
## 关键框架
"""
        for fw in self.frameworks:
            content += f"- {fw}\n"

        content += """
## 决策规则
"""
        for rule in self.decision_rules:
            content += f"- {rule}\n"

        content += """
## 心智模型
"""
        for model in self.mental_models:
            content += f"- {model}\n"

        content += """
## 常见坑点
"""

        for pitfall in self.common_pitfalls:
            content += f"- {pitfall}\n"

        content += """
## 案例
"""

        for i, example in enumerate(self.examples, 1):
            # Strip existing "案例 X:" or "Example X:" prefix from the content
            import re
            cleaned = re.sub(r'^案例\s*\d+[：:]\s*', '', str(example).strip())
            cleaned = re.sub(r'^Example\s*\d+:\s*', '', cleaned, flags=re.IGNORECASE)
            content += f"案例 {i}: {cleaned}\n"

        content += f"""
---

来源章节: {', '.join(self.source_chapters)}
"""

        return content




# ============================================================================
# PDF Extractor
# ============================================================================

# ---- 文本层质量指标（审计 R15 / 阶段 6 后半）----
# 旧实现只认 `(cid:n)` 一种形态，判据是「每 10 字符的 CID token 数 > 0.3」，
# 与注释里写的 30% 占比并不是一回事（分母多除了 10，实际约等于 3%）。
# 真实 PDF 的乱码至少有四种形态，单一正则覆盖不到：
#   1. 子集字体缺 ToUnicode → pdfminer 输出 `(cid:NNNN)`；
#   2. 字体/编码表损坏 → 替换字符 U+FFFD；
#   3. 文本层是空壳或只剩控制字符 → 可打印字符比例低；
#   4. 排版被拆碎、一字一行 → 单字符行占比高。
# 因此改成 4 个可量化指标 + 显式阈值：命中哪条规则就把数值写进日志与结果，
# 不再是只打「乱码」两个字。阈值都可用构造字符串直接命中，不依赖真实扫描件。
CID_PATTERN = re.compile(r'\(cid:\d+\)')
REPLACEMENT_CHAR = '\ufffd'

# 乱码判定阈值：任意一条命中即视为「文本层不可信」
GARBLED_CID_RATIO = 0.05              # (cid:n) token 占用的字符占比 ≥5%
GARBLED_REPLACEMENT_RATIO = 0.02      # U+FFFD 占比 ≥2%
GARBLED_PRINTABLE_RATIO = 0.85        # 可打印字符占比 <85%
GARBLED_SINGLE_CHAR_LINE_RATIO = 0.5  # 单字符行占非空行 ≥50%
# 行级指标需要足够样本，避免两三行碎片被误判
GARBLED_LINE_SAMPLE_MIN = 5
# 有效字符低于此数视为「几乎没有文本层」（扫描件最常见）
MIN_TEXT_LAYER_CHARS = 20

# extract 阶段 0 章节时的机器可读归因（app.py 的 reason 白名单只认这几个）
EXTRACT_REASON_NO_TEXT = 'no_text_layer'
EXTRACT_REASON_GARBLED = 'garbled_text'
EXTRACT_REASON_UNSTRUCTURED = 'unstructured_text'


@dataclass(frozen=True)
class TextQuality:
    """文本层质量指标；所有比例以「去空白后的字符数」为分母。"""

    chars: int
    printable_ratio: float
    replacement_ratio: float
    cid_ratio: float
    single_char_line_ratio: float
    lines: int

    def describe(self) -> str:
        """一行式指标串，日志与结果复用同一份口径。"""
        return (
            f"chars={self.chars} lines={self.lines} "
            f"printable={self.printable_ratio:.2f} "
            f"replacement={self.replacement_ratio:.2f} "
            f"cid={self.cid_ratio:.2f} "
            f"single_char_line={self.single_char_line_ratio:.2f}"
        )

    def as_dict(self) -> Dict:
        return {
            'chars': self.chars,
            'lines': self.lines,
            'printable_ratio': round(self.printable_ratio, 4),
            'replacement_ratio': round(self.replacement_ratio, 4),
            'cid_ratio': round(self.cid_ratio, 4),
            'single_char_line_ratio': round(self.single_char_line_ratio, 4),
        }


def measure_text_quality(text: str) -> TextQuality:
    """统计文本层质量指标（纯函数，测试可直接构造字符串命中阈值）。"""
    raw = text or ''
    meaningful = re.sub(r'\s+', '', raw)
    chars = len(meaningful)
    if chars == 0:
        return TextQuality(0, 0.0, 0.0, 0.0, 0.0, 0)

    cid_chars = sum(len(token) for token in CID_PATTERN.findall(raw))
    replacement = meaningful.count(REPLACEMENT_CHAR)
    printable = sum(
        1 for ch in meaningful
        if ch != REPLACEMENT_CHAR and ch.isprintable()
    )
    non_empty_lines = [line.strip() for line in raw.split('\n') if line.strip()]
    single_char_lines = sum(1 for line in non_empty_lines if len(line) == 1)

    return TextQuality(
        chars=chars,
        printable_ratio=printable / chars,
        replacement_ratio=replacement / chars,
        cid_ratio=min(1.0, cid_chars / chars),
        single_char_line_ratio=(
            single_char_lines / len(non_empty_lines) if non_empty_lines else 0.0
        ),
        lines=len(non_empty_lines),
    )


def detect_garbled_rules(quality: TextQuality) -> List[str]:
    """返回命中的乱码规则（含阈值与实测值）；空列表表示文本层可信。"""
    rules = []
    if quality.chars == 0:
        return rules
    if quality.cid_ratio >= GARBLED_CID_RATIO:
        rules.append(f"cid_ratio={quality.cid_ratio:.2f}>={GARBLED_CID_RATIO}")
    if quality.replacement_ratio >= GARBLED_REPLACEMENT_RATIO:
        rules.append(
            f"replacement_ratio={quality.replacement_ratio:.2f}"
            f">={GARBLED_REPLACEMENT_RATIO}"
        )
    if quality.printable_ratio < GARBLED_PRINTABLE_RATIO:
        rules.append(
            f"printable_ratio={quality.printable_ratio:.2f}<{GARBLED_PRINTABLE_RATIO}"
        )
    if (
        quality.lines >= GARBLED_LINE_SAMPLE_MIN
        and quality.single_char_line_ratio >= GARBLED_SINGLE_CHAR_LINE_RATIO
    ):
        rules.append(
            f"single_char_line_ratio={quality.single_char_line_ratio:.2f}"
            f">={GARBLED_SINGLE_CHAR_LINE_RATIO}"
        )
    return rules


@dataclass
class ExtractionReport:
    """一次提取的诊断结果：指标 + 乱码判定 + 0 章节时的归因。"""

    pages_total: int = 0
    pages_with_text: int = 0
    quality: TextQuality = field(default_factory=lambda: measure_text_quality(''))
    cleaned_quality: Optional[TextQuality] = None
    ocr_sampled: bool = False
    garbled: bool = False
    garbled_rules: List[str] = field(default_factory=list)
    reason: Optional[str] = None
    error: Optional[str] = None

    def describe(self) -> str:
        text = (
            f"pages_with_text={self.pages_with_text}/{self.pages_total} "
            f"{self.quality.describe()}"
        )
        if self.cleaned_quality is not None:
            text += f" cleaned[{self.cleaned_quality.describe()}]"
        return text

    def as_dict(self) -> Dict:
        """进 results['stages']['extract'] 的字段；reason 只在 0 章节时出现。"""
        data = {
            'pages_total': self.pages_total,
            'pages_with_text': self.pages_with_text,
            'quality': self.quality.as_dict(),
            'garbled': self.garbled,
        }
        if self.cleaned_quality is not None:
            data['cleaned_quality'] = self.cleaned_quality.as_dict()
        if self.garbled_rules:
            data['garbled_rules'] = list(self.garbled_rules)
        if self.ocr_sampled:
            data['ocr_sampled'] = True
        if self.reason:
            data['reason'] = self.reason
        if self.error:
            data['error'] = self.error
        return data


class PDFExtractor:
    """Extract text from PDF and structure into chapters.

    Supports two extraction modes:
    1. Text mode (default): Uses pdfplumber to extract text directly
    2. OCR mode (fallback): Uses PyMuPDF + Tesseract OCR when text extraction
       produces garbled output (e.g. CID-encoded fonts)

    提取结果同时写进 ``self.report``（ExtractionReport）：文本层指标、
    命中的乱码规则、以及 0 章节时的机器可读归因（reason），供上层映射文案。
    """

    def __init__(self, pdf_path: Path):
        self.pdf_path = Path(pdf_path)
        self._ocr_available = self._check_ocr_available()
        self.report = ExtractionReport()

    def _check_ocr_available(self) -> bool:
        """Check if OCR dependencies are available."""
        try:
            import fitz  # PyMuPDF
            import pytesseract
            from PIL import Image
            # Check tesseract binary
            import subprocess
            result = subprocess.run(['tesseract', '--version'],
                                    capture_output=True, timeout=5)
            if result.returncode == 0:
                safe_log("[PDFExtractor] OCR mode available (PyMuPDF + Tesseract)")
                return True
        except Exception:
            pass
        safe_log("[PDFExtractor] OCR mode not available, text-only extraction")
        return False

    def _classify_empty(self) -> str:
        """0 章节时的归因：区分「没文本层 / 文本层乱码 / 章节结构不可识别」。

        顺序是刻意的：乱码优先于「无文本层」，因为乱码文档确实有文本层，
        只是不可读，报「疑似扫描版」会把用户引到错误的处理方式（重扫 vs 换源）。
        """
        report = self.report
        if report.garbled:
            return EXTRACT_REASON_GARBLED
        if report.quality.chars < MIN_TEXT_LAYER_CHARS:
            return EXTRACT_REASON_NO_TEXT
        return EXTRACT_REASON_UNSTRUCTURED

    def _finalize(self, chapters: List[Chapter]) -> List[Chapter]:
        """0 章节时写入 reason 并输出指标；有章节则保持 reason 为空。

        解析过程本身抛异常时（report.error 已置位）不做归因：把「文件打不开」
        说成「疑似扫描版」会误导用户，这类留给上层按通用失败处理。
        """
        if chapters or self.report.error:
            return chapters
        self.report.reason = self._classify_empty()
        safe_log(
            f"[PDFExtractor] 0 章节: reason={self.report.reason} "
            f"{self.report.describe()}"
        )
        return chapters

    def _clean_cid_text(self, text: str) -> str:
        """
        Clean CID-encoded text by removing garbled tokens.
        
        When pdfplumber encounters embedded fonts with custom encoding,
        it outputs characters as (cid:NNNN). This function removes those
        tokens while preserving any readable text.
        """
        # Remove (cid:NNNN) tokens
        cleaned = CID_PATTERN.sub('', text)
        # Clean up multiple spaces
        cleaned = re.sub(r'  +', ' ', cleaned)
        # Clean up empty lines
        cleaned = re.sub(r'\n\s*\n\s*\n', '\n\n', cleaned)
        return cleaned.strip()

    def _extract_with_ocr_sample(self, max_pages: int = 30) -> List[Tuple[int, str]]:
        """
        Extract text using OCR on a SAMPLE of pages (for TOC and key pages).
        
        OCR is too slow for full document processing. Instead, we OCR only
        the first few pages to extract the Table of Contents, then use
        page-range splitting for the rest.
        
        Args:
            max_pages: Maximum number of pages to OCR (default 30)
            
        Returns:
            List of (page_num, text) tuples
        """
        try:
            import fitz
            from PIL import Image
            import pytesseract
            import io

            doc = fitz.open(str(self.pdf_path))
            total_pages = len(doc)
            pages_to_ocr = min(max_pages, total_pages)
            pages_text = []

            safe_log(f"[PDFExtractor] OCR sampling first {pages_to_ocr} of {total_pages} pages")

            for page_num in range(pages_to_ocr):
                page = doc[page_num]
                pix = page.get_pixmap(dpi=150)
                img = Image.open(io.BytesIO(pix.tobytes('png')))
                text = pytesseract.image_to_string(img, lang='chi_sim+eng')
                if text.strip():
                    pages_text.append((page_num + 1, text))

                if (page_num + 1) % 10 == 0:
                    safe_log(f"[PDFExtractor] OCR processed {page_num + 1}/{pages_to_ocr} pages")

            doc.close()
            safe_log(f"[PDFExtractor] OCR sampling complete: {len(pages_text)} pages")
            return pages_text

        except Exception as e:
            safe_log(f"[PDFExtractor] OCR sampling failed: {e}")
            return []

    def extract(self) -> List[Chapter]:
        """
        Extract text from PDF and structure into chapters.

        Strategy:
        1. First try pdfplumber text extraction
        2. Measure the text layer (printable/CID/replacement/single-char lines);
           if any garbled rule fires, clean CID tokens and try OCR for the TOC
        3. Detect chapter headings from extracted text
        4. Structure content into Chapter objects

        结果同时写入 ``self.report``；0 章节时 report.reason 给出归因
        （no_text_layer / garbled_text / unstructured_text），供上层映射文案。

        Returns:
            List of Chapter objects
        """
        structured_content = []
        current_chapter = None
        consecutive_short_lines = 0
        self.report = ExtractionReport()

        try:
            # Step 1: Try pdfplumber first
            pages_text = []
            total_pages = 0

            with pdfplumber.open(self.pdf_path) as pdf:
                total_pages = len(pdf.pages)
                for page_num, page in enumerate(pdf.pages, 1):
                    text = page.extract_text()
                    if text:
                        pages_text.append((page_num, text))

            # Step 2: Measure the text layer before trusting it
            all_text = '\n'.join(t for _, t in pages_text)
            quality = measure_text_quality(all_text)
            report = ExtractionReport(
                pages_total=total_pages,
                pages_with_text=len(pages_text),
                quality=quality,
            )
            self.report = report
            safe_log(f"[PDFExtractor] 文本层指标: {report.describe()}")

            rules = detect_garbled_rules(quality)
            if rules:
                report.garbled = True
                report.garbled_rules = rules
                safe_log(f"[PDFExtractor] 判定乱码: {'; '.join(rules)}")
                # Clean CID tokens from pdfplumber text (preserves readable portions)
                cleaned_pages = []
                for page_num, text in pages_text:
                    cleaned = self._clean_cid_text(text)
                    if cleaned.strip():
                        cleaned_pages.append((page_num, cleaned))

                # Try OCR on first few pages to get TOC titles
                ocr_toc_titles = []
                if self._ocr_available:
                    ocr_pages = self._extract_with_ocr_sample(max_pages=15)
                    if ocr_pages:
                        report.ocr_sampled = True
                        ocr_toc_titles = self._extract_toc_titles(ocr_pages)
                        safe_log(f"[PDFExtractor] OCR found {len(ocr_toc_titles)} TOC entries")

                # Use cleaned text for content, OCR titles for chapter detection
                pages_text = cleaned_pages
                report.cleaned_quality = measure_text_quality(
                    '\n'.join(t for _, t in pages_text)
                )
                safe_log(f"[PDFExtractor] 清洗后指标: {report.cleaned_quality.describe()}")

                # Try chapter detection with OCR titles on cleaned text
                if ocr_toc_titles:
                    structured_content = self._structure_with_toc(pages_text, ocr_toc_titles)
                    if len(structured_content) > 1:
                        safe_log(f"[PDFExtractor] Used OCR TOC to create {len(structured_content)} chapters")
                        return structured_content

                # Fallback: split by page ranges
                safe_log("[PDFExtractor] Using page-range splitting for garbled PDF")
                structured_content = self._split_by_pages(pages_text)
                safe_log(f"[PDFExtractor] Split into {len(structured_content)} sections")
                return self._finalize(structured_content)

            # Step 3: Structure into chapters
            # Collect all TOC entries first to help chapter detection
            toc_titles = self._extract_toc_titles(pages_text)
            if toc_titles:
                safe_log(f"[PDFExtractor] Found {len(toc_titles)} TOC entries: {toc_titles[:5]}...")

            for page_num, text in pages_text:
                lines = text.split('\n')
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue

                    # Track consecutive short lines (potential false positives)
                    if len(line) < 10:
                        consecutive_short_lines += 1
                    else:
                        consecutive_short_lines = 0

                    # Skip if we've seen too many short lines (likely just paragraph breaks)
                    if consecutive_short_lines > 5:
                        continue

                    # Detect chapter headings
                    is_heading = self._is_chapter_heading(line)

                    # Also check if this line matches a TOC title
                    if not is_heading and toc_titles:
                        for toc_title in toc_titles:
                            # Clean both strings for comparison
                            clean_line = re.sub(r'\s+', '', line)
                            clean_toc = re.sub(r'\s+', '', toc_title)
                            if clean_line and clean_toc and clean_line == clean_toc:
                                is_heading = True
                                line = toc_title  # Use the cleaner TOC title
                                break

                    if is_heading:
                        if current_chapter and len(current_chapter.content) > 10:
                            structured_content.append(current_chapter)
                        elif current_chapter and len(current_chapter.content) <= 10:
                            pass

                        current_chapter = Chapter(
                            title=line,
                            content=[],
                            page=page_num
                        )
                        consecutive_short_lines = 0
                    elif current_chapter:
                        current_chapter.content.append(line)
                    else:
                        if not structured_content:
                            structured_content.append(Chapter(
                                title='Introduction',
                                content=[],
                                page=1
                            ))
                        structured_content[0].content.append(line)

            # Add last chapter if it has content
            if current_chapter and len(current_chapter.content) > 10:
                structured_content.append(current_chapter)

            # Post-process: merge very small chapters
            structured_content = self._merge_small_chapters(structured_content)

            # If only 1 chapter (likely failed detection), split by page ranges
            if len(structured_content) <= 1 and len(pages_text) > 10:
                safe_log("[PDFExtractor] Only 1 chapter detected, splitting by page ranges")
                structured_content = self._split_by_pages(pages_text)

        except Exception as e:
            safe_log(f"[PDFExtractor] Error: {e}")
            import traceback
            traceback.print_exc()
            self.report.error = str(e)

        safe_log(f"[PDFExtractor] Extracted {len(structured_content)} chapters")
        return self._finalize(structured_content)

    def _extract_toc_titles(self, pages_text: List[Tuple[int, str]]) -> List[str]:
        """
        Extract chapter titles from Table of Contents pages.

        Looks for TOC patterns in the first 15 pages of the document.
        """
        toc_titles = []
        toc_pattern = re.compile(
            r'^((?:第[一二三四五六七八九十百零\d]+[章节篇部分]|'
            r'Chapter\s+\d+|'
            r'\d+\.\s+[^\d]|'
            r'[一二三四五六七八九十]+[、．.])\s*.+?)\s*[.…·…]+$'
        )

        for page_num, text in pages_text[:15]:  # Check first 15 pages
            lines = text.split('\n')
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                match = toc_pattern.match(line)
                if match:
                    title = match.group(1).strip()
                    if 3 < len(title) < 60:
                        toc_titles.append(title)

        return toc_titles

    def _structure_with_toc(self, pages_text: List[Tuple[int, str]], toc_titles: List[str]) -> List[Chapter]:
        """
        Structure PDF content using TOC titles found via OCR.
        
        Since the main text is garbled, we use the TOC titles from OCR
        to determine page boundaries for each chapter.
        """
        if not toc_titles:
            return []

        # For each TOC title, try to find its position in the PDF
        # by searching for partial text matches in cleaned pages
        chapter_pages = []  # List of (title, start_page)
        
        for title in toc_titles:
            # Search for this title in the pages
            # Since text is garbled, we look for readable portions
            found_page = None
            # Extract readable parts from the title (non-CID portions)
            readable_parts = [p.strip() for p in re.split(r'[\s]+', title) if len(p.strip()) > 2]
            
            for page_num, text in pages_text:
                for part in readable_parts:
                    if part in text:
                        found_page = page_num
                        break
                if found_page:
                    break
            
            if found_page:
                chapter_pages.append((title, found_page))
        
        # If we couldn't find specific pages, distribute evenly
        if not chapter_pages and toc_titles:
            safe_log("[PDFExtractor] Could not locate TOC titles in pages, distributing evenly")
            total_pages = len(pages_text)
            pages_per_chapter = total_pages // len(toc_titles)
            for i, title in enumerate(toc_titles):
                start_page_idx = i * pages_per_chapter
                if start_page_idx < len(pages_text):
                    chapter_pages.append((title, pages_text[start_page_idx][0]))
        
        # Build chapters from page ranges
        chapters = []
        for i, (title, start_page) in enumerate(chapter_pages):
            # Determine end page
            if i + 1 < len(chapter_pages):
                end_page = chapter_pages[i + 1][1] - 1
            else:
                end_page = pages_text[-1][0] if pages_text else start_page
            
            # Collect content from pages in range
            content = []
            for page_num, text in pages_text:
                if start_page <= page_num <= end_page:
                    for line in text.split('\n'):
                        line = line.strip()
                        if line and len(line) > 2:  # Skip very short lines
                            content.append(line)
            
            if content:
                chapters.append(Chapter(
                    title=title,
                    content=content,
                    page=start_page
                ))
        
        return chapters

    def _split_by_pages(self, pages_text: List[Tuple[int, str]]) -> List[Chapter]:
        """
        Fallback: Split PDF into chapters by page ranges when heading detection fails.

        Groups pages into roughly equal-sized chapters.
        """
        total_pages = len(pages_text)
        # Aim for chapters of ~20 pages each, with a minimum of 5
        chapter_size = max(5, min(20, total_pages // 5))

        chapters = []
        for i in range(0, total_pages, chapter_size):
            chunk = pages_text[i:i + chapter_size]
            start_page = chunk[0][0]
            end_page = chunk[-1][0]

            content = []
            for _, text in chunk:
                for line in text.split('\n'):
                    line = line.strip()
                    if line:
                        content.append(line)

            if content:
                title = f"Section {len(chapters) + 1} (Pages {start_page}-{end_page})"
                chapters.append(Chapter(
                    title=title,
                    content=content,
                    page=start_page
                ))

        return chapters

    def _merge_small_chapters(self, chapters: List[Chapter]) -> List[Chapter]:
        """Merge very small chapters into their neighbors."""
        if len(chapters) <= 1:
            return chapters

        merged = []
        i = 0

        while i < len(chapters):
            current = chapters[i]

            # Skip Introduction (keep it as is)
            if current.title == 'Introduction':
                merged.append(current)
                i += 1
                continue

            # If chapter is too small (< 20 lines), merge with previous
            if len(current.content) < 20 and merged:
                merged[-1].content.extend(current.content)
                merged[-1].title = f"{merged[-1].title} + {current.title}"
                i += 1
            # If chapter is small (< 50 lines) and next one is related, merge them
            elif len(current.content) < 50 and i + 1 < len(chapters):
                # Merge with next chapter
                next_chapter = chapters[i + 1]
                current.content.extend(next_chapter.content)
                current.title = f"{current.title} + {next_chapter.title}"
                merged.append(current)
                i += 2
            else:
                merged.append(current)
                i += 1

        return merged

    def _is_chapter_heading(self, line: str) -> bool:
        """
        Check if a line is likely a chapter heading.

        Uses strict patterns to avoid false positives:
        - English: Chapter 1, Part I, 1. Introduction
        - Chinese: 第一章, 第一部分, 一、xxx, （一）xxx

        Returns:
            True if the line matches a chapter heading pattern
        """
        # Remove common punctuation for comparison
        clean_line = line.strip('：:、,，')

        # Skip very short lines (less than 3 chars) or very long lines (more than 50 chars)
        if len(clean_line) < 3 or len(clean_line) > 50:
            return False

        # Strict chapter patterns (must match exactly)
        patterns = [
            # English patterns - very specific
            r'^Chapter\s+\d+',  # "Chapter 1" exactly
            r'^CHAPTER\s+[IVXLCDM]+',  # "CHAPTER I" exactly
            r'^Part\s+[IVXLCDM]+',  # "Part I" exactly
            r'^\d+\.\s+[A-Z]',  # "1. Introduction" (with capital letter)

            # Chinese patterns - very specific
            r'^第[一二三四五六七八九十百]+[章节篇部分]',  # "第一章", "第二章"
            r'^[一二三四五六七八九十]+[、．.]',  # "一、", "二．" (single digit)
            r'^（[一二三四五六七八九十]+）',  # "（一）" exactly
            r'^\([一二三四五六七八九十]+\)',  # "(一)" exactly
        ]

        for pattern in patterns:
            if re.match(pattern, clean_line):
                return True

        return False


# ============================================================================
# Semantic Density Analyzer
# ============================================================================

class SemanticDensityAnalyzer:
    """Analyze semantic density of chapters using LLM.

    Optimizations:
    - Batch processing: Analyze multiple chapters in one LLM call
    - Parallel processing: Use thread pool for concurrent analysis
    - Smart filtering: Skip low-value chapters
    """

    def __init__(self, llm_client: LLMClient, batch_size: int = 5, max_workers: int = 3):
        """
        Initialize analyzer.

        Args:
            llm_client: LLM client
            batch_size: Number of chapters to analyze in one batch
            max_workers: Maximum number of concurrent workers
        """
        self.client = llm_client
        self.batch_size = batch_size
        self.max_workers = max_workers
        # 降级原因汇总（并发批次会写入，需加锁），由 pipeline 透出到 metadata
        self.degradations: List[str] = []
        self._degradation_lock = threading.Lock()

    def _mark_degraded(self, reason: str) -> None:
        """记录一次降级原因，供产物 metadata 暴露。"""
        with self._degradation_lock:
            if reason not in self.degradations:
                self.degradations.append(reason)

    def analyze(self, chapters: List[Chapter]) -> List[Chapter]:
        """
        Analyze semantic density for all chapters with optimizations.

        Args:
            chapters: List of chapters to analyze

        Returns:
            List of chapters with density scores
        """
        safe_log(f"[DensityAnalyzer] Analyzing {len(chapters)} chapters (batch_size={self.batch_size}, max_workers={self.max_workers})...")

        # Filter out low-value chapters (Introduction or very short)
        chapters_to_analyze = []
        chapters_to_skip = []

        for i, chapter in enumerate(chapters):
            if chapter.title == 'Introduction' or len(chapter.content) < 20:
                # Assign default score
                chapter.density_score = 30
                chapter.key_concepts = ['introduction']
                chapter.trigger_scenarios = ['getting started']
                chapters_to_skip.append(chapter)
                safe_log(f"[DensityAnalyzer] Skipping low-value chapter {i+1}: {chapter.title}")
            else:
                chapters_to_analyze.append(chapter)

        safe_log(f"[DensityAnalyzer] Will analyze {len(chapters_to_analyze)} chapters, skipping {len(chapters_to_skip)}")

        if not chapters_to_analyze:
            safe_log(f"[DensityAnalyzer] No chapters to analyze")
            return chapters

        # Split into batches
        batches = [
            chapters_to_analyze[i:i + self.batch_size]
            for i in range(0, len(chapters_to_analyze), self.batch_size)
        ]

        safe_log(f"[DensityAnalyzer] Created {len(batches)} batches")

        # Analyze batches in parallel
        import concurrent.futures

        all_results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            # Submit batch analysis tasks
            future_to_batch = {
                executor.submit(self._analyze_batch, batch, idx): (idx, batch)
                for idx, batch in enumerate(batches)
            }

            # Collect results as they complete
            for future in concurrent.futures.as_completed(future_to_batch):
                batch_idx, batch = future_to_batch[future]
                try:
                    analyzed_batch = future.result()
                    all_results.extend(analyzed_batch)
                    safe_log(f"[DensityAnalyzer] Completed batch {batch_idx+1}/{len(batches)}")
                except Exception as e:
                    safe_log(f"[DensityAnalyzer] Batch {batch_idx+1} failed: {e}")
                    self._mark_degraded(f"density_batch_exception:{type(e).__name__}")
                    # Assign default scores
                    for chapter in batch:
                        chapter.density_score = 50
                        chapter.key_concepts = ['unknown']
                        chapter.trigger_scenarios = ['general use']
                        all_results.append(chapter)

        safe_log(f"[DensityAnalyzer] Analysis complete")
        return chapters

    def _analyze_batch(self, batch: List[Chapter], batch_idx: int) -> List[Chapter]:
        """
        Analyze a batch of chapters in one LLM call.

        Args:
            batch: List of chapters to analyze
            batch_idx: Batch index for logging

        Returns:
            List of analyzed chapters
        """
        safe_log(f"[DensityAnalyzer] Analyzing batch {batch_idx+1}: {len(batch)} chapters")

        try:
            # Prepare batch data
            batch_data = []
            for i, chapter in enumerate(batch):
                chapter_text = chapter.text
                if len(chapter_text) > 1000:
                    chapter_text = chapter_text[:1000] + "..."

                batch_data.append({
                    'index': i,
                    'title': chapter.title,
                    'content': chapter_text
                })

            # Use LLM to analyze batch
            system_prompt = f"""You are an expert at analyzing document content density.

Analyze the provided {len(batch)} chapter texts and provide for each chapter:
1. Density score (0-100): How much valuable information density this chapter contains
2. Key concepts (3-5): Main concepts or topics in this chapter
3. Trigger scenarios (3-5): When this knowledge would be applied in practice

Return your response in JSON format:
{{
    "results": [
        {{
            "index": 0,
            "density_score": 85,
            "key_concepts": ["concept1", "concept2", "concept3"],
            "trigger_scenarios": ["scenario1", "scenario2", "scenario3"]
        }},
        ...
    ]
}}

Guidelines:
- Density score: Higher score means more concentrated, actionable information
- Key concepts: Main topics, not generic terms
- Trigger scenarios: Specific, concrete situations where this knowledge applies
- Use the 'index' field to match results to chapters
"""

            # Format batch content for LLM
            batch_content = "\n\n---\n\n".join([
                f"Chapter {item['index']+1}: {item['title']}\n\n{item['content']}"
                for item in batch_data
            ])

            messages = [
                SystemMessage(content=system_prompt),
                HumanMessage(content=batch_content)
            ]

            response = self.client.invoke(
                messages=messages,
                model=resolve_model_name(),
                temperature=0.3,
                max_completion_tokens=2000
            )

            # Parse response（围栏 / 前后说明 / 尾随逗号 / 截断都在 parse_json_block 里处理）
            result_text = self._extract_text_from_response(response)
            parsed = parse_json_block(
                result_text, expect='dict', required_keys=('results',)
            )
            results = parsed.data.get('results') if parsed.ok else None

            if parsed.ok and not isinstance(results, list):
                # {"results": "oops"} 这类结构错配：给出显式原因，而不是等
                # 后续 .get() 抛 AttributeError 被记成「密度分析异常」
                self._mark_degraded('density_schema:results_not_list')
                safe_log(f"  [Degraded] density results is not a list: {type(results).__name__}")
                for chapter in batch:
                    chapter.density_score = 50
                    chapter.key_concepts = ['unknown']
                    chapter.trigger_scenarios = ['general use']
            elif parsed.ok:
                if parsed.repaired:
                    # 回复被截断后补全：拿到的分数是半截数据，必须留痕
                    self._mark_degraded('density_json_truncated_repaired')
                covered = set()
                for result in results:
                    idx = result.get('index', 0)
                    if idx < len(batch):
                        covered.add(idx)
                        batch[idx].density_score = result.get('density_score', 50)
                        batch[idx].key_concepts = result.get('key_concepts', [])
                        batch[idx].trigger_scenarios = result.get('trigger_scenarios', [])

                        safe_log(f"  [{idx+1}] {batch[idx].title[:30]}... - Density: {batch[idx].density_score}, "
                              f"Concepts: {len(batch[idx].key_concepts)}, Scenarios: {len(batch[idx].trigger_scenarios)}")
                missing = [i for i in range(len(batch)) if i not in covered]
                if missing:
                    # 有章节没拿到结果：落到默认分，且必须留痕（否则 0 分静默下沉）
                    self._mark_degraded('density_json_partial')
                    safe_log(f"  [Degraded] density partial: {len(missing)}/{len(batch)} chapters unmatched")
                    for i in missing:
                        batch[i].density_score = 50
                        batch[i].key_concepts = ['unknown']
                        batch[i].trigger_scenarios = ['general use']
            else:
                # Fallback: assign default scores（降级必须可见，否则等于静默）
                self._mark_degraded(f"density_json:{parsed.error}")
                safe_log(f"  [Degraded] density fallback for batch {batch_idx+1}: {parsed.error}")
                for chapter in batch:
                    chapter.density_score = 50
                    chapter.key_concepts = ['unknown']
                    chapter.trigger_scenarios = ['general use']

        except Exception as e:
            safe_log(f"  Error analyzing batch: {e}")
            self._mark_degraded(f"density_exception:{type(e).__name__}")
            import traceback
            traceback.print_exc()

            # Assign default scores
            for chapter in batch:
                chapter.density_score = 50
                chapter.key_concepts = ['unknown']
                chapter.trigger_scenarios = ['general use']

        return batch

    def _extract_text_from_response(self, response) -> str:
        """Extract text from LLM response."""
        return _response_text(response)


# ============================================================================
# Knowledge Fuser
# ============================================================================

class KnowledgeFuser:
    """Fuse similar chapters into skill groups."""

    def __init__(self, similarity_threshold: float = 0.6):
        self.similarity_threshold = similarity_threshold

    def fuse(self, chapters: List[Chapter]) -> List[List[Chapter]]:
        """
        Group similar chapters together.

        Args:
            chapters: List of chapters with density scores and key concepts

        Returns:
            List of chapter groups (each group will become one skill)
        """
        safe_log(f"[KnowledgeFuser] Fusing {len(chapters)} chapters...")

        # Sort by density score (highest first)
        sorted_chapters = sorted(chapters, key=lambda c: c.density_score, reverse=True)

        # Create groups based on key concepts
        groups = []
        used_chapters = set()

        for i, chapter in enumerate(sorted_chapters):
            if i in used_chapters:
                continue

            # Start a new group
            group = [chapter]
            used_chapters.add(i)

            # Find similar chapters
            for j, other_chapter in enumerate(sorted_chapters):
                if j in used_chapters:
                    continue

                similarity = self._calculate_similarity(chapter, other_chapter)
                if similarity >= self.similarity_threshold:
                    group.append(other_chapter)
                    used_chapters.add(j)

            groups.append(group)

        safe_log(f"[KnowledgeFuser] Created {len(groups)} groups")
        return groups

    def _calculate_similarity(self, chapter1: Chapter, chapter2: Chapter) -> float:
        """
        Calculate similarity between two chapters.

        Args:
            chapter1: First chapter
            chapter2: Second chapter

        Returns:
            Similarity score (0-1)
        """
        # Concept overlap
        concepts1 = set(chapter1.key_concepts)
        concepts2 = set(chapter2.key_concepts)

        if not concepts1 or not concepts2:
            return 0.0

        intersection = concepts1 & concepts2
        union = concepts1 | concepts2

        concept_similarity = len(intersection) / len(union) if union else 0.0

        # Trigger scenario overlap
        scenarios1 = set(chapter1.trigger_scenarios)
        scenarios2 = set(chapter2.trigger_scenarios)

        if not scenarios1 or not scenarios2:
            return concept_similarity

        scenario_intersection = scenarios1 & scenarios2
        scenario_union = scenarios1 | scenarios2

        scenario_similarity = len(scenario_intersection) / len(scenario_union) if scenario_union else 0.0

        # Combined similarity
        return (concept_similarity + scenario_similarity) / 2


# ============================================================================
# Standard Skill Generator
# ============================================================================

class StandardSkillGenerator:
    """Generate standard Claude Code Skills."""

    def __init__(self, llm_client: LLMClient, language: str = "English"):
        self.client = llm_client
        self.language = language

    def generate(self, chapter_group: List[Chapter]) -> Skill:
        """
        Generate a standard skill from a group of chapters.

        Args:
            chapter_group: List of related chapters

        Returns:
            Skill object（LLM 输出不可解析时返回带 degraded 标记的模板技能）

        Raises:
            SkillGenerationError: 章节分组为空，连模板都无从生成——这是调用方
                缺陷/上游数据缺失，必须显式失败，不能伪装成降级成功。
        """
        if not chapter_group:
            raise SkillGenerationError(
                "chapter_group is empty: nothing to generate a skill from"
            )

        # Combine chapter content
        combined_title = chapter_group[0].title
        if len(chapter_group) > 1:
            combined_title = f"{combined_title} (+{len(chapter_group)-1} related sections)"

        combined_content = []
        for chapter in chapter_group:
            combined_content.append(f"## {chapter.title}")
            combined_content.append(chapter.text)

        full_text = '\n\n'.join(combined_content)

        # Limit text length
        if len(full_text) > 8000:
            full_text = full_text[:8000] + "..."

        safe_log(f"[SkillGenerator] Generating skill: {combined_title}")

        # Use LLM to generate standard skill
        system_prompt = f"""你是一个擅长创建 Claude Code 技能的专家，熟悉 Anthropic 官方的技能指南。

你的任务是把提供的章节内容转换成结构化的技能格式。

## 语言要求
所有输出内容必须用中文填写。

## 技能格式要求

你的回复必须是以下 JSON 格式：
{{
    "skill_id": "skill-name-用连字符连接的英文",
    "name": "技能名称（简洁好记）",
    "description": "当遇到[具体场景]时使用这个技能。这个技能涵盖了[主要内容]。",
    "use_when": [
        "具体场景 1",
        "具体场景 2",
        "具体场景 3",
        "具体场景 4",
        "具体场景 5"
    ],
    "core_principle": "用 2-3 句话解释核心概念或原则",
    "how_to_execute": "用祈使句写的分步操作指南（分析、创建、验证等）",
    "frameworks": [
        "框架名称：一句话解释这个框架是什么、什么时候用",
        "另一个框架：...",
        "...（从书中提取 3-5 个命名框架）"
    ],
    "decision_rules": [
        "可执行的规则：当发生 X 时，做 Y（或者不要做 Z）",
        "...（提取 3-5 条具体的决策规则）"
    ],
    "mental_models": [
        "心智模型名称：一句话解释底层原理",
        "...（提取 2-4 个核心心智模型）"
    ],
    "common_pitfalls": [
        "坑点 1：以及如何避免",
        "坑点 2：以及如何避免",
        "坑点 3：以及如何避免"
    ],
    "examples": [
        "案例 1：[具体例子]",
        "案例 2：[具体例子]",
        "案例 3：[具体例子]"
    ]
}}

## Critical Requirements

1. **YAML Frontmatter**:
   - skill_id: Must be lowercase, use hyphens instead of spaces, English only
   - description: MUST start with "Use this skill when" and include specific trigger scenarios
   - The description field is CRITICAL - it determines when Claude triggers this skill

2. **When to Use Section**:
   - MUST include at least 5 specific scenarios
   - Each scenario should be concrete and actionable
   - Include common, edge case, and performance-sensitive scenarios

3. **Core Principle**:
   - Explain the fundamental concept in 2-3 sentences
   - Focus on the "why" and "what", not the "how"

4. **How to Execute**:
   - Use imperative form (Analyze, Create, Validate, Implement, etc.)
   - Provide step-by-step instructions
   - Be actionable and specific

5. **Common Pitfalls**:
   - Include 3-5 common mistakes
   - Explain how to avoid each pitfall
   - Focus on practical issues developers face

6. **Key Frameworks**:
   - Extract 3-5 named frameworks from the book
   - Each must have a clear name and one-sentence explanation
   - Frameworks are reusable, structured ways of thinking (e.g., "SWOT", "Porter's Five Forces")

7. **Decision Rules**:
   - Extract 3-5 concrete, actionable decision rules
   - Rules should be specific enough to apply directly (not vague advice)
   - Format: "When X, do Y" or "Don't do Z because..."

8. **Mental Models**:
   - Extract 2-4 core mental models underlying the book's ideas
   - These are deep, transferable principles that work across contexts
   - Each should have a name and a one-sentence explanation

9. **Examples**:
   - Provide 2-3 concrete examples
   - Examples should be realistic and detailed
   - Show when and how to apply the skill

10. **Writing Style**:
   - Use imperative form throughout ("Analyze" not "Analyzing")
   - Be concise and actionable
   - Avoid generic filler content
   - Focus on what Claude needs to know

## Quality Checklist
- [ ] skill_id is lowercase with hyphens
- [ ] description starts with "Use this skill when"
- [ ] use_when has 5+ specific scenarios
- [ ] frameworks has 3+ named frameworks with explanations
- [ ] decision_rules has 3+ actionable rules
- [ ] mental_models has 2+ core models
- [ ] how_to_execute uses imperative form
- [ ] common_pitfalls includes 3+ items
- [ ] examples are concrete and specific
- [ ] No generic filler content

Now convert the provided content into a standard Skill format. Output ONLY the JSON, no explanation."""

        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=f"Title: {combined_title}\n\nContent:\n{full_text}")
        ]

        try:
            response = self.client.invoke(
                messages=messages,
                model=resolve_model_name(),
                temperature=0.3,
                max_completion_tokens=4000
            )

            result_text = self._extract_text_from_response(response)
            parsed = parse_json_block(
                result_text, expect='dict', required_keys=('name', 'description')
            )

            if parsed.ok:
                result_data = parsed.data
                skill = Skill(
                    skill_id=result_data.get('skill_id', f'skill-{uuid.uuid4().hex[:8]}'),
                    name=result_data.get('name', combined_title),
                    description=result_data.get('description', 'A skill for this topic'),
                    use_when=result_data.get('use_when', []),
                    core_principle=result_data.get('core_principle', ''),
                    how_to_execute=result_data.get('how_to_execute', ''),
                    frameworks=result_data.get('frameworks', []),
                    decision_rules=result_data.get('decision_rules', []),
                    mental_models=result_data.get('mental_models', []),
                    common_pitfalls=result_data.get('common_pitfalls', []),
                    examples=result_data.get('examples', []),
                    source_chapters=[c.title for c in chapter_group],
                    # 截断已被修复说明模型输出不完整，内容只能算降级
                    degraded=parsed.repaired,
                    degradation_reason='json_truncated_repaired' if parsed.repaired else None,
                )
                safe_log(f"  Generated skill: {skill.skill_id}")
                if skill.degraded:
                    safe_log(f"  [Degraded] skill {skill.skill_id}: {skill.degradation_reason}")
                return skill

            safe_log(f"  [Degraded] skill JSON unparsable: {parsed.error}")
            return self._generate_fallback_skill(
                chapter_group, reason=f"json_parse_failed:{parsed.error}"
            )

        except Exception as e:
            safe_log(f"  Error generating skill: {e}")
            import traceback
            traceback.print_exc()
            return self._generate_fallback_skill(
                chapter_group, reason=f"llm_error:{type(e).__name__}"
            )

    def _extract_text_from_response(self, response) -> str:
        """Extract text from LLM response."""
        return _response_text(response)

    def _generate_fallback_skill(self, chapter_group: List[Chapter], reason: str) -> Skill:
        """Generate a fallback skill when LLM fails.

        回退产物必须带降级标记，不能像以前那样静默伪装成正常技能。
        """
        chapter = chapter_group[0]
        skill_id = f'skill-{uuid.uuid4().hex[:8]}'

        return Skill(
            skill_id=skill_id,
            name=chapter.title,
            description=f"Use this skill when working with concepts from {chapter.title}.",
            use_when=chapter.trigger_scenarios if chapter.trigger_scenarios else ["When working with this topic"],
            core_principle=f"This skill covers key concepts from {chapter.title}.",
            how_to_execute="1. Understand the context\n2. Apply the relevant principles\n3. Validate the results",
            frameworks=[],
            decision_rules=[],
            mental_models=[],
            common_pitfalls=["Not understanding the context", "Skipping validation steps", "Overlooking edge cases"],
            examples=[f"Example: Apply this to {chapter.title}"],
            source_chapters=[c.title for c in chapter_group],
            degraded=True,
            degradation_reason=reason,
        )



# ============================================================================
# Book Skill Builder (Layered Output)
# ============================================================================

class BookSkillBuilder:
    """Build a layered book-level skill structure (Book-to-Skill style)."""

    def __init__(self, llm_client, book_title: str, language: str = "zh"):
        self.client = llm_client
        self.book_title = book_title
        self.language = language
        # 书籍级元数据降级原因，pipeline 会合并进 metadata.json
        self.degradations: List[str] = []

    def _generate_book_metadata(self, skills: List[Skill]) -> Dict:
        """Generate book-level metadata via LLM: slug, description, category, scenarios."""
        # Collect all skill summaries to give LLM context
        skills_summary = []
        for i, skill in enumerate(skills):
            skills_summary.append(f"{i+1}. {skill.name}: {skill.description[:100]}")
        skills_text = "\n".join(skills_summary)

        system_prompt = f"""你是一个擅长创建 Claude Code 技能的专家。现在需要你为一本完整的书生成技能包的元数据。

## 书名
《{self.book_title}》

## 这本书包含的技能模块：
{skills_text}

## 任务
请生成这个技能包的元数据，用 JSON 格式输出：

{{
    "slug": "英文连字符形式的技能名（比如 positioning、atomic-habits、deep-work）",
    "description": "完整的技能描述，格式：[分类标签]：从《书名》提炼的核心技能包，包含[核心内容列举]。适用于[列举 3-5 个适用场景]。触发词：[列举 5-8 个用户可能会说的关键词]。",
    "category": "技能分类（比如 marketing、productivity、psychology、business、self-improvement 等）",
    "scenarios": [
        "具体适用场景 1（要具体，不要说'应用书中理念'这种废话）",
        "具体适用场景 2",
        "具体适用场景 3",
        "具体适用场景 4",
        "具体适用场景 5"
    ]
}}

## 要求
1. slug 必须是小写英文，用连字符连接
2. description 必须包含触发词，这样 AI 才能知道什么时候自动调用这个技能
3. scenarios 要具体，比如"为新产品做品牌定位时"，不要"应用书中知识时"
4. 所有内容用中文（slug 除外）
"""

        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content="请生成这本书的技能元数据：")
        ]

        try:
            safe_log(f"[BookSkillBuilder] Generating book metadata via LLM...")
            response = self.client.invoke(
                messages=messages,
                model=resolve_model_name(),
                temperature=0.3,
                max_completion_tokens=1000,
            )
            result_text = _response_text(response)

            parsed = parse_json_block(
                result_text, expect='dict', required_keys=('slug', 'description')
            )
            if parsed.ok:
                metadata = parsed.data
                if parsed.repaired:
                    self.degradations.append('book_metadata_json_truncated_repaired')
                safe_log(f"[BookSkillBuilder] Book metadata generated: slug={metadata.get('slug')}")
                return metadata

            self.degradations.append(f"book_metadata_json:{parsed.error}")
            safe_log(f"[BookSkillBuilder] Book metadata degraded: {parsed.error}, using fallback")
        except Exception as e:
            self.degradations.append(f"book_metadata_exception:{type(e).__name__}")
            safe_log(f"[BookSkillBuilder] Failed to generate book metadata: {e}, using fallback")

        # Fallback: basic metadata
        return {
            "slug": self.book_title.lower().replace(' ', '-'),
            "description": f"从《{self.book_title}》提炼的核心技能包。",
            "category": "general",
            "scenarios": ["需要应用这本书的理念时", "需要做相关领域决策时", "想快速回顾这本书的核心原则时"]
        }

    def build(self, skills: List[Skill], chapter_groups: List[List[Chapter]]) -> Dict:
        """
        Build layered output structure from generated skills.

        Returns:
            Dict with all file paths and contents
        """
        files = {}

        # 0. Generate book-level metadata via LLM
        self.metadata = self._generate_book_metadata(skills)

        # 1. Core SKILL.md (index + overview)
        files['SKILL.md'] = self._build_core_skill_md(skills)

        # 2. Chapters (one file per skill/chapter group)
        chapters_dir = {}
        for i, skill in enumerate(skills):
            chapter_name = f"{i+1:02d}-{skill.skill_id}.md"
            chapters_dir[chapter_name] = skill.to_markdown()
        files['chapters'] = chapters_dir

        # 3. Glossary
        files['glossary.md'] = self._build_glossary(skills)

        # 4. Patterns
        files['patterns.md'] = self._build_patterns(skills)

        # 5. Cheatsheet
        files['cheatsheet.md'] = self._build_cheatsheet(skills)

        return files

    def _degradation_reasons(self, skills: List[Skill]) -> List[str]:
        """汇总书籍级与技能级降级原因（去重排序），供产物标记使用。"""
        reasons = list(self.degradations)
        for skill in skills:
            if getattr(skill, 'degraded', False):
                reasons.append(skill.degradation_reason or 'skill_degraded_unknown')
        return sorted(set(reasons))

    def _build_frontmatter(self, skills: List[Skill]) -> str:
        """用 yaml.safe_dump 生成核心 SKILL.md 的 frontmatter。

        description / category 里出现冒号、引号、换行、`#` 时依然是合法 YAML；
        generated 用运行时 UTC ISO8601，不再是写死日期。
        """
        meta = self.metadata
        front_metadata: Dict[str, object] = {
            'version': '1.0.0',
            'category': meta.get('category', 'general'),
            'source': f'《{self.book_title}》',
            'generated': utc_now_iso(),
        }
        reasons = self._degradation_reasons(skills)
        if reasons:
            front_metadata['degraded'] = True
            front_metadata['degraded_reason'] = '; '.join(reasons)

        payload = {
            'name': meta.get('slug') or self.book_title.lower().replace(' ', '-'),
            'description': meta.get('description') or f"从《{self.book_title}》提炼的核心技能包。",
            'metadata': front_metadata,
        }
        return yaml.safe_dump(
            payload, allow_unicode=True, sort_keys=False, width=10 ** 9
        ).strip()

    def _build_core_skill_md(self, skills: List[Skill]) -> str:
        """Build the core SKILL.md (index + overview) in Chinese, with proper metadata."""
        meta = self.metadata

        lines = [
            "---",
            self._build_frontmatter(skills),
            "---",
            "",
            f"# 《{self.book_title}》",
            "",
            f"本技能包从《{self.book_title}》中提炼而成，包含全书的核心框架、决策规则和心智模型，可直接用于实战决策。",
            "",
            "## 什么时候用",
        ]

        # Use LLM-generated scenarios, fallback to default
        scenarios = meta.get("scenarios", [])
        if not scenarios:
            scenarios = ["需要应用这本书的理念时", "需要做相关领域决策时", "想快速回顾这本书的核心原则时"]

        for scenario in scenarios:
            lines.append(f"- {scenario}")

        lines.extend([
            "",
            "## 核心框架索引",
        ])

        for i, skill in enumerate(skills):
            lines.append(f"{i+1}. **{skill.name}** — [详情](chapters/{i+1:02d}-{skill.skill_id}.md)")
            desc = skill.description[:120] if skill.description else ""
            lines.append(f"   {desc}...")
            lines.append("")

        lines.extend([
            "## 快速决策指南",
            "",
            "| 如果你在... | 看这里 |",
            "|--------------|--------|",
        ])

        # Use use_when from each skill, take first 2 per skill for more rows
        row_count = 0
        for i, skill in enumerate(skills):
            for use_when in skill.use_when[:2]:  # 2 scenarios per skill
                if row_count >= 8:  # Max 8 rows
                    break
                lines.append(f"| {use_when[:60]} | [第{i+1}章](chapters/{i+1:02d}-{skill.skill_id}.md) |")
                row_count += 1
            if row_count >= 8:
                break

        lines.extend([
            "",
            "## 附加资源",
            "- [词汇表](glossary.md) — 关键术语和定义",
            "- [模式与技巧](patterns.md) — 常见模式和方法论",
            "- [速查表](cheatsheet.md) — 一页纸快速参考",
            "",
            "---",
            f"*从《{self.book_title}》生成 · v1.0.0*",
        ])

        return "\n".join(lines)


    def _build_glossary(self, skills: List[Skill]) -> str:
        """Build glossary.md from all skills."""
        lines = [
            f"# 词汇表 — 《{self.book_title}》",
            "",
            "本书的关键术语和概念解释。",
            "",
        ]

        # Extract terms from mental models and frameworks
        terms = []
        seen = set()
        for skill in skills:
            # Extract from mental models
            for model in skill.mental_models:
                # Support both Chinese and English colons
                parts = None
                if "：" in model:
                    parts = model.split("：", 1)
                elif ":" in model:
                    parts = model.split(":", 1)
                if parts and len(parts) == 2:
                    name = parts[0].strip()
                    desc = parts[1].strip()
                    if name not in seen and len(name) > 1:
                        seen.add(name)
                        terms.append((name, desc))

            # Also extract from frameworks
            for fw in skill.frameworks:
                parts = None
                if "：" in fw:
                    parts = fw.split("：", 1)
                elif ":" in fw:
                    parts = fw.split(":", 1)
                if parts and len(parts) == 2:
                    name = parts[0].strip()
                    desc = parts[1].strip()
                    if name not in seen and len(name) > 1:
                        seen.add(name)
                        terms.append((name, desc))

        for name, desc in terms:
            lines.append(f"## {name}")
            lines.append(f"{desc}")
            lines.append("")

        if not terms:
            lines.append("（暂未提取到关键术语）")

        return "\n".join(lines)

    def _build_patterns(self, skills: List[Skill]) -> str:
        """Build patterns.md from all skills."""
        lines = [
            f"# 模式与技巧 — 《{self.book_title}》",
            "",
            "本书中的常见模式、方法论和最佳实践。",
            "",
        ]

        for skill in skills:
            lines.append(f"## {skill.name}")
            lines.append("")
            for fw in skill.frameworks:
                lines.append(f"- {fw}")
            lines.append("")

        return "\n".join(lines)

    def _build_cheatsheet(self, skills: List[Skill]) -> str:
        """Build cheatsheet.md (one-page quick reference)."""
        lines = [
            f"# 速查表 — 《{self.book_title}》",
            "",
            "一页纸快速参考：核心规则一目了然。",
            "",
            "## 决策规则",
        ]

        for skill in skills:
            for rule in skill.decision_rules:
                lines.append(f"- {rule}")

        lines.extend([
            "",
            "## 常见坑点",
        ])

        for skill in skills:
            for pitfall in skill.common_pitfalls:
                lines.append(f"- {pitfall}")

        lines.extend([
            "",
            "## 心智模型",
        ])

        for skill in skills:
            for model in skill.mental_models:
                lines.append(f"- {model}")

        return "\n".join(lines)


# ============================================================================
# Pipeline Orchestrator
# ============================================================================

class PDF2SkillsPipeline:
    """Orchestrate the complete PDF to Skills pipeline.

    Performance optimizations:
    - Batch processing for semantic density analysis
    - Parallel processing with thread pool
    - Smart filtering of low-value chapters
    """

    def __init__(
        self,
        pdf_path: Path,
        output_dir: Path,
        language: str = "English",
        batch_size: int = 5,
        max_workers: int = 3,
        progress_callback=None,
        book_title: str = None
    ):
        """
        Initialize pipeline.

        Args:
            pdf_path: Path to PDF file
            output_dir: Path to output directory
            language: Output language
            batch_size: Number of chapters to analyze in one batch
            max_workers: Maximum number of concurrent workers
            progress_callback: Optional callback function(progress, step) to update progress
            book_title: Optional book title (overrides pdf_path.stem)
        """
        self.pdf_path = Path(pdf_path)
        self.output_dir = Path(output_dir)
        self.language = language
        self.batch_size = batch_size
        self.max_workers = max_workers
        self.progress_callback = progress_callback
        self.book_title = book_title

        # Initialize LLM client
        ctx = Context(
            run_id=str(uuid.uuid4()),
            space_id=os.getenv('COZE_PROJECT_SPACE_ID', ''),
            project_id=os.getenv('COZE_PROJECT_ID', '')
        )
        self.llm_client = _get_llm_client(ctx)

    def run(self) -> Dict:
        """
        Run the complete pipeline.

        Returns:
            Dictionary with results and metadata
        """
        safe_log("\n" + "="*70)
        safe_log(" PDF to Skills Pipeline")
        safe_log("="*70 + "\n")

        results = {
            'pdf_path': str(self.pdf_path),
            'language': self.language,
            'stages': {}
        }

        # Stage 1: Extract PDF
        safe_log("[Stage 1/4] Extracting PDF...")
        if self.progress_callback and not self.progress_callback(20, "正在解析 PDF 文本..."):
            safe_log("[Pipeline] Stopped at Stage 1")
            return results
        extractor = PDFExtractor(self.pdf_path)
        chapters = extractor.extract()
        # 指标与归因（reason）进结果，供上层在 0 技能时给出可解释文案
        results['stages']['extract'] = {
            'chapters': len(chapters),
            **extractor.report.as_dict(),
        }

        # Stage 2: Analyze semantic density (optimized)
        safe_log("\n[Stage 2/4] Analyzing semantic density...")
        if self.progress_callback and not self.progress_callback(50, "正在分析内容密度..."):
            safe_log("[Pipeline] Stopped at Stage 2")
            return results
        analyzer = SemanticDensityAnalyzer(
            self.llm_client,
            batch_size=self.batch_size,
            max_workers=self.max_workers
        )
        chapters = analyzer.analyze(chapters)
        results['stages']['density'] = {
            'analyzed': len(chapters),
            'avg_density': sum(c.density_score for c in chapters) / len(chapters) if chapters else 0
        }

        # Stage 3: Fuse knowledge
        safe_log("\n[Stage 3/4] Fusing knowledge...")
        if self.progress_callback and not self.progress_callback(70, "正在整合知识框架..."):
            safe_log("[Pipeline] Stopped at Stage 3")
            return results
        fuser = KnowledgeFuser()
        chapter_groups = fuser.fuse(chapters)
        results['stages']['fusion'] = {'groups': len(chapter_groups)}

        # Stage 4: Generate skills
        safe_log("\n[Stage 4/4] Generating skills...")
        if self.progress_callback and not self.progress_callback(80, "正在生成技能文档..."):
            safe_log("[Pipeline] Stopped at Stage 4")
            return results
        generator = StandardSkillGenerator(self.llm_client, self.language)
        skills = []
        total_groups = len(chapter_groups)
        for i, group in enumerate(chapter_groups):
            # Check if should stop before generating each skill
            if self.progress_callback:
                progress = 80 + (i + 1) / total_groups * 10  # 80% to 90%
                if not self.progress_callback(int(progress), f"正在生成第 {i+1}/{total_groups} 个技能..."):
                    safe_log(f"[Pipeline] Stopped at skill {i+1}/{total_groups}")
                    break
            safe_log(f"  Generating skill {i+1}/{total_groups}...")
            skill = generator.generate(group)
            skills.append(skill)
            time.sleep(0.5)  # Rate limiting

        results['stages']['generation'] = {
            'skills': len(skills),
            'degraded': sum(1 for skill in skills if skill.degraded),
        }
        results['skills'] = skills

        # 密度分析阶段的降级也要能被上层看到（此前是静默给默认分）
        results.setdefault('degradations', [])
        for reason in getattr(analyzer, 'degradations', []):
            if reason not in results['degradations']:
                results['degradations'].append(reason)

        safe_log("\n" + "="*70)
        safe_log(f" Pipeline Complete: {len(skills)} skills generated")
        safe_log("="*70 + "\n")

        return results

    def save_results(self, results: Dict) -> Path:
        """
        Save generated skills to layered book-level directory structure.

        Structure:
            output/
            ├── SKILL.md           # Core index + overview
            ├── chapters/          # Per-skill detail files
            │   ├── 01-xxx.md
            │   └── 02-yyy.md
            ├── glossary.md        # Key terms
            ├── patterns.md        # Frameworks & techniques
            └── cheatsheet.md      # One-page quick reference

        Args:
            results: Results from run()

        Returns:
            Path to output directory
        """
        safe_log(f"\n[Save] Saving layered skill structure to {self.output_dir}...")
        skills_to_save = results.get('skills', [])
        safe_log(f"[Save] Skills to save: {len(skills_to_save)}")

        # Create output directory
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Build layered structure
        book_title = self.book_title or self.pdf_path.stem.replace('-', ' ').title()
        builder = BookSkillBuilder(
            llm_client=self.llm_client,
            book_title=book_title,
            language=self.language
        )
        # 上游阶段（密度分析等）的降级先灌进 builder，保证 SKILL.md frontmatter
        # 与 metadata.json 的降级口径一致；build 内新产生的再回写 results
        degradations = results.setdefault('degradations', [])
        for reason in degradations:
            if reason not in builder.degradations:
                builder.degradations.append(reason)

        layered = builder.build(skills_to_save, results.get('stages', {}).get('groups', []))

        for reason in builder.degradations:
            if reason not in degradations:
                degradations.append(reason)

        # Save core SKILL.md
        (self.output_dir / "SKILL.md").write_text(layered['SKILL.md'], encoding='utf-8')
        safe_log("  Saved: SKILL.md (core index)")

        # Save chapters
        chapters_dir = self.output_dir / "chapters"
        chapters_dir.mkdir(exist_ok=True)
        for fname, content in layered['chapters'].items():
            (chapters_dir / fname).write_text(content, encoding='utf-8')
        safe_log(f"  Saved: chapters/ ({len(layered['chapters'])} files)")

        # Save glossary
        (self.output_dir / "glossary.md").write_text(layered['glossary.md'], encoding='utf-8')
        safe_log("  Saved: glossary.md")

        # Save patterns
        (self.output_dir / "patterns.md").write_text(layered['patterns.md'], encoding='utf-8')
        safe_log("  Saved: patterns.md")

        # Save cheatsheet
        (self.output_dir / "cheatsheet.md").write_text(layered['cheatsheet.md'], encoding='utf-8')
        safe_log("  Saved: cheatsheet.md")

        # Save metadata
        self._save_metadata(results)

        safe_log(f"\n[Save] Complete! Output: {self.output_dir}")
        return self.output_dir

    def _generate_index(self, results: Dict):
        """Generate index.md for the skills collection."""
        index_path = self.output_dir / "index.md"

        content = f"""# {self.pdf_path.stem.title()} Skills Collection

This collection of skills is derived from "{self.pdf_path.name}". It provides domain-specific guidance to help users apply knowledge from this document effectively.

## Available Skills

| Skill | Description | Use When |
|-------|-------------|----------|
"""

        for skill in results['skills']:
            use_when_preview = skill.use_when[0] if skill.use_when else "Various scenarios"
            content += f"| [{skill.skill_id}]({skill.skill_id}/SKILL.md) | {skill.description} | {use_when_preview} |\n"

        content += """
## Quick Navigation
"""

        # Group skills by trigger scenarios
        categories = defaultdict(list)
        for skill in results['skills']:
            for scenario in skill.use_when[:2]:  # First 2 scenarios
                categories[scenario[:20]].append(skill)

        for category, skills in sorted(categories.items()):
            content += f"\n### {category}\n"
            for skill in skills:
                content += f"- **{skill.skill_id}**: {skill.name}\n"

        content += """

## How to Use

To leverage this collection, you can either:
1. **Direct Invocation**: Explicitly ask to use a specific skill by name
2. **Contextual Routing**: Describe your current task or problem, and Claude will identify the most relevant skill

These skills are designed to be integrated into your daily workflow, providing practical guidance from the original document.
"""

        index_path.write_text(content, encoding='utf-8')
        safe_log(f"  Saved: index.md")

    def _save_metadata(self, results: Dict):
        """Save generation metadata."""
        safe_log(f"[Metadata] Saving metadata...")
        safe_log(f"[Metadata] Total skills to save: {len(results['skills'])}")

        metadata = {
            'source': str(self.pdf_path),
            'language': self.language,
            'generated_at': utc_now_iso(),
            'total_skills': len(results['skills']),
            'skills': []
        }

        for idx, skill in enumerate(results['skills']):
            skill_info = {
                'skill_id': skill.skill_id,
                'name': skill.name,
                'description': skill.description
            }
            if getattr(skill, 'degraded', False):
                skill_info['degraded'] = True
                skill_info['degradation_reason'] = skill.degradation_reason or 'unknown'
            metadata['skills'].append(skill_info)
            if idx < 5 or idx >= len(results['skills']) - 2:  # Show first 5 and last 2
                safe_log(f"[Metadata]   {idx+1}. {skill.skill_id}: {skill.name}")

        # 降级可见：解析失败/回退模板的产物必须在 metadata.json 里留痕，不能静默
        degradations = list(results.get('degradations') or [])
        for skill in results['skills']:
            if getattr(skill, 'degraded', False):
                degradations.append(skill.degradation_reason or 'skill_degraded_unknown')
        metadata['degraded'] = bool(degradations)
        metadata['degradations'] = sorted(set(degradations))
        if degradations:
            safe_log(f"[Metadata] Degraded output: {metadata['degradations']}")

        metadata_path = self.output_dir / 'metadata.json'
        with open(metadata_path, 'w', encoding='utf-8') as f:
            json.dump(metadata, f, indent=2, ensure_ascii=False)

        safe_log(f"[Metadata] Saved metadata.json with {len(metadata['skills'])} skills")


# ============================================================================
# Main Entry Point
# ============================================================================

def process_pdf_to_skills(
    pdf_path: str,
    output_dir: str,
    language: str = "English",
    batch_size: int = 5,
    max_workers: int = 3
) -> Dict:
    """
    Main function to process PDF to skills.

    Args:
        pdf_path: Path to PDF file
        output_dir: Path to output directory
        language: Output language (English/Chinese)
        batch_size: Number of chapters to analyze in one batch (default: 5)
        max_workers: Maximum number of concurrent workers (default: 3)

    Returns:
        Results dictionary
    """
    pipeline = PDF2SkillsPipeline(pdf_path, output_dir, language, batch_size, max_workers)
    results = pipeline.run()
    pipeline.save_results(results)
    return results


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='Convert PDF to Claude Code Skills')
    parser.add_argument('pdf_path', help='Path to PDF file')
    parser.add_argument('--output-dir', '-o', default='output_skills', help='Output directory')
    parser.add_argument('--language', '-l', default='English', help='Output language')
    args = parser.parse_args()

    process_pdf_to_skills(args.pdf_path, args.output_dir, args.language)
