"""阶段 6 技能数 golden：离线跑完整流水线，锁死技能数与每章技能分布。

输入全部读取 tests/fixtures/ 落盘夹具（normal_text_3page.pdf、sample.epub、
llm_responses.json），缺失时直接失败，不跳过、不现场生成。

LLM 通过回放录制响应注入，不发真实请求；任何切章、密度、融合、生成逻辑
一旦改变最终技能数或技能来源章节，精确等值断言会立即变红。

sample.epub 是合法 EPUB，但 PDFExtractor 只支持 PDF：这里断言它走的是
「解析失败」路径（extract.error 非空、无 reason 归因、0 技能、不调 LLM），
不把 0 技能当成 golden 成功基线。
"""

import json
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = TESTS_DIR / "fixtures"
sys.path.insert(0, str(TESTS_DIR / "stubs"))
sys.path.insert(0, str(TESTS_DIR.parent / "src"))

import pdf_to_skills  # noqa: E402
from pdf_to_skills import PDF2SkillsPipeline  # noqa: E402


class _FakeResponse:
    def __init__(self, content):
        self.content = content


class _ReplayClient:
    """按提示词类型回放 tests/fixtures/llm_responses.json 中的录制响应。"""

    def __init__(self, responses):
        self.responses = responses
        self.calls = {"density": 0, "skill": 0, "metadata": 0}

    def invoke(self, messages=None, **kwargs):
        text = "\n".join(
            getattr(message, "content", str(message)) for message in (messages or [])
        )
        if "content density" in text:
            self.calls["density"] += 1
            return _FakeResponse(self.responses["density_batch"])
        if "元数据" in text:
            self.calls["metadata"] += 1
            return _FakeResponse(self.responses["book_metadata"])
        if "技能格式要求" in text:
            self.calls["skill"] += 1
            return _FakeResponse(self.responses["skill_generation"])
        raise AssertionError(f"未识别的 LLM 调用提示词: {text[:120]!r}")


def _fixture_path(name):
    path = FIXTURES_DIR / name
    assert path.is_file(), f"缺少夹具文件: {path}（可用 tests/fixtures/generate_fixtures.py 重新生成）"
    return path


def _load_llm_responses():
    path = _fixture_path("llm_responses.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _skill_distribution(skills):
    """每章被多少技能引用：{章节标题: 技能数}，用于锁住每章技能分布。"""
    distribution = {}
    for skill in skills:
        for chapter_title in skill.source_chapters:
            distribution[chapter_title] = distribution.get(chapter_title, 0) + 1
    return distribution


def _run_pipeline(fixture_name, tmp_path, monkeypatch):
    """用录制响应离线跑完整流程；默认 LLM 工厂被调用即失败。"""
    responses = _load_llm_responses()
    client = _ReplayClient(responses)

    def _forbid_real_client(ctx):
        raise AssertionError("离线 golden 不应走真实 LLM 客户端工厂")

    monkeypatch.setattr(pdf_to_skills, "_get_llm_client", _forbid_real_client)
    pipeline = PDF2SkillsPipeline(
        _fixture_path(fixture_name), tmp_path / "out", "zh", llm_client=client
    )
    return pipeline.run(), client


def test_golden_normal_pdf_skill_count_and_distribution(tmp_path, monkeypatch):
    results, client = _run_pipeline("normal_text_3page.pdf", tmp_path, monkeypatch)

    assert results["stages"]["extract"]["chapters"] == 1
    assert results["stages"]["density"] == {"analyzed": 1, "avg_density": 88.0}
    assert results["stages"]["fusion"] == {"groups": 1}
    assert results["stages"]["generation"] == {"skills": 1, "degraded": 0}

    assert len(results["skills"]) == 1
    assert results["skills"][0].skill_id == "pricing-anchors"
    assert results["skills"][0].degraded is False
    assert results["degradations"] == []
    assert _skill_distribution(results["skills"]) == {
        "Chapter 1: Deterministic Heading"
        " + Chapter 2: Deterministic Heading"
        " + Chapter 3: Deterministic Heading": 1
    }
    assert client.calls == {"density": 1, "skill": 1, "metadata": 0}


def test_epub_reports_parse_error_without_skills_or_llm_calls(tmp_path, monkeypatch):
    """EPUB 不是 golden 成功基线：必须落在解析失败路径。

    已知缺口：PDFExtractor 的宽泛 except 吞掉 pdfplumber 的 PDFSyntaxError，
    error 只有 pdfminer 原始异常文本，没有 EPUB/不支持 的机器可读 reason。
    """
    results, client = _run_pipeline("sample.epub", tmp_path, monkeypatch)
    extract = results["stages"]["extract"]

    assert extract["chapters"] == 0
    assert extract["error"] == "No /Root object! - Is this really a PDF?"
    assert "reason" not in extract, "解析失败不应被归因成 no_text_layer 等文本层原因"
    assert results["stages"]["density"] == {"analyzed": 0, "avg_density": 0}
    assert results["stages"]["fusion"] == {"groups": 0}
    assert results["stages"]["generation"] == {"skills": 0, "degraded": 0}

    assert results["skills"] == []
    assert _skill_distribution(results["skills"]) == {}
    assert client.calls == {"density": 0, "skill": 0, "metadata": 0}
