"""阶段 1 验收：tests/fixtures/ 落盘夹具读取与录制 LLM 响应回放。

二进制夹具由 tests/fixtures/generate_fixtures.py 生成并随仓库提交；
LLM 响应 JSON 为离线伪造/录制值，测试通过假 client 注入，不发真实请求。
夹具缺失时直接失败，不跳过、不现场生成。
"""

import io
import json
import sys
import zipfile
from pathlib import Path

import yaml

TESTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = TESTS_DIR / "fixtures"
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(TESTS_DIR / "stubs"))
sys.path.insert(0, str(TESTS_DIR.parent / "src"))

import extractor_samples as samples  # noqa: E402
from pdf_to_skills import (  # noqa: E402
    BookSkillBuilder,
    Chapter,
    EXTRACT_REASON_NO_TEXT,
    PDFExtractor,
    SemanticDensityAnalyzer,
    StandardSkillGenerator,
)

FIXTURE_NAMES = (
    "normal_text_3page.pdf",
    "scanned_blank_3page.pdf",
    "sample.epub",
    "llm_responses.json",
    "generate_fixtures.py",
)


class _FakeResponse:
    def __init__(self, content):
        self.content = content


class _ReplayClient:
    """按夹具中录制的响应文本回放，记录调用参数。"""

    def __init__(self, content):
        self.content = content
        self.calls = []

    def invoke(self, messages=None, **kwargs):
        self.calls.append(kwargs)
        return _FakeResponse(self.content)


def _load_llm_responses():
    path = FIXTURES_DIR / "llm_responses.json"
    assert path.is_file(), f"缺少 LLM 响应夹具: {path}"
    return json.loads(path.read_text(encoding="utf-8"))


def _chapter():
    return Chapter(
        title="Chapter 1: Pricing",
        content=[f"Paragraph {i}: pricing and value content." for i in range(25)],
        page=1,
    )


def test_fixture_files_exist():
    missing = [name for name in FIXTURE_NAMES if not (FIXTURES_DIR / name).is_file()]
    assert not missing, f"缺少夹具: {missing}"


def test_normal_text_sample_is_three_pages(tmp_path):
    path = tmp_path / "normal.pdf"
    path.write_bytes(samples.normal_text_pdf_bytes())
    extractor = PDFExtractor(path)
    chapters = extractor.extract()

    assert extractor.report.pages_total == 3
    assert extractor.report.pages_with_text == 3
    assert len(chapters) == 1
    assert extractor.report.reason is None


def test_scanned_blank_sample_has_no_text_layer(tmp_path):
    path = tmp_path / "scanned.pdf"
    path.write_bytes(samples.scanned_blank_pdf_bytes())
    extractor = PDFExtractor(path)

    assert extractor.extract() == []
    assert extractor.report.pages_total == 3
    assert extractor.report.reason == EXTRACT_REASON_NO_TEXT


def test_epub_sample_is_valid_zip_container():
    raw = samples.epub_bytes()
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        assert zf.read("mimetype") == b"application/epub+zip"
        assert "META-INF/container.xml" in zf.namelist()


def test_recorded_density_response_drives_analyzer():
    responses = _load_llm_responses()
    chapter = _chapter()
    analyzer = SemanticDensityAnalyzer(
        _ReplayClient(responses["density_batch"]), batch_size=5
    )

    analyzer.analyze([chapter])

    assert chapter.density_score == 88
    assert chapter.key_concepts == ["定价锚点", "价值感知"]
    assert analyzer.degradations == []


def test_recorded_skill_response_drives_generator():
    responses = _load_llm_responses()
    skill = StandardSkillGenerator(
        _ReplayClient(responses["skill_generation"])
    ).generate([_chapter()])

    assert skill.degraded is False
    assert skill.skill_id == "pricing-anchors"
    assert skill.name == "价格锚点"


def test_recorded_metadata_response_drives_book_builder():
    responses = _load_llm_responses()
    skill = StandardSkillGenerator(
        _ReplayClient(responses["skill_generation"])
    ).generate([_chapter()])
    builder = BookSkillBuilder(
        _ReplayClient(responses["book_metadata"]), "Pricing Book"
    )

    files = builder.build([skill], [])

    content = files["SKILL.md"]
    assert content.startswith("---\n")
    _, frontmatter_text, body = content.split("---\n", 2)
    frontmatter = yaml.safe_load(frontmatter_text)
    assert frontmatter["name"] == "pricing-anchors"
    assert frontmatter["description"] == "定价策略速查"
    assert frontmatter["metadata"]["category"] == "marketing"
    when_section = body.split("## 什么时候用", 1)[1].split("## 核心框架索引", 1)[0]
    scenarios = [line[2:] for line in when_section.splitlines() if line.startswith("- ")]
    assert scenarios == ["给新产品定价时"]
    assert builder.degradations == []
