"""LLM 输出健壮性（阶段 6 后半）：解析容错、降级可见、YAML frontmatter、无硬编码。

覆盖点：
- parse_json_block：围栏 / 前后说明 / 尾随逗号 / 截断 / 非 JSON；
- 解析失败必须留下降级标记（Skill、metadata.json、SKILL.md frontmatter）；
- 特殊字符 description 的 frontmatter 能被 yaml.safe_load 原样解析回来；
- generated 是运行时 UTC ISO8601，模型名走配置；
- 完全无法产出（空章节分组）抛明确异常，不退化成「降级成功」。
"""

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR / "stubs"))
sys.path.insert(0, str(TESTS_DIR.parent / "src"))

from llm import config as llm_config  # noqa: E402
from llm.json_output import parse_json_block, strip_code_fences  # noqa: E402
import pdf_to_skills  # noqa: E402
from pdf_to_skills import (  # noqa: E402
    BookSkillBuilder,
    Chapter,
    KnowledgeFuser,
    PDF2SkillsPipeline,
    SemanticDensityAnalyzer,
    Skill,
    SkillGenerationError,
    StandardSkillGenerator,
    utc_now_iso,
)

SPECIAL_DESCRIPTION = (
    '当遇到「定价: 涨价还是降价?」时使用: 先看 "价值锚点", 再评估 #1 风险\n'
    "第二行包含单引号 'quote' 与制表符\t尾随"
)


class _FakeResponse:
    def __init__(self, content):
        self.content = content


class _FakeClient:
    """按固定文本返回的 LLM 替身，记录调用参数。"""

    def __init__(self, content):
        self.content = content
        self.calls = []

    def invoke(self, messages=None, **kwargs):
        self.calls.append(kwargs)
        return _FakeResponse(self.content)


def _split_frontmatter(markdown: str):
    """取出 SKILL.md 的 frontmatter 与正文。"""
    assert markdown.startswith("---\n"), markdown[:40]
    rest = markdown[4:]
    end = rest.index("\n---\n")
    return rest[:end], rest[end + 5:]


def _frontmatter(markdown: str) -> dict:
    raw, _body = _split_frontmatter(markdown)
    data = yaml.safe_load(raw)
    assert isinstance(data, dict), data
    return data


def _chapter(title="Chapter 1: Pricing", lines=25):
    return Chapter(
        title=title,
        content=[f"Paragraph {i}: pricing and value content." for i in range(lines)],
        page=1,
    )


def _make_skill(**overrides) -> Skill:
    payload = dict(
        skill_id="pricing-anchors",
        name="价格锚点",
        description="当需要给新产品定价时使用。",
        use_when=["给新产品定价时"],
        core_principle="价值先于价格。",
        how_to_execute="1. 找锚点\n2. 定区间",
        common_pitfalls=["只对比成本"],
        examples=["案例 1：把高价套餐放最左"],
        frameworks=[],
        decision_rules=[],
        mental_models=[],
        source_chapters=["Chapter 1"],
    )
    payload.update(overrides)
    return Skill(**payload)


# ---------------------------------------------------------------------------
# parse_json_block：围栏 / 前后说明 / 尾随逗号 / 截断 / 非 JSON
# ---------------------------------------------------------------------------

class TestParseJsonBlock:
    def test_plain_object(self):
        parsed = parse_json_block('{"a": 1}')
        assert parsed.ok is True
        assert parsed.data == {"a": 1}
        assert parsed.repaired is False

    def test_code_fenced_json(self):
        text = '```json\n{"a": 1, "b": [1, 2]}\n```'
        parsed = parse_json_block(text, expect="dict")
        assert parsed.ok is True
        assert parsed.data == {"a": 1, "b": [1, 2]}

    def test_fenced_without_language_tag(self):
        parsed = parse_json_block('```\n{"a": true}\n```', expect="dict")
        assert parsed.ok is True and parsed.data == {"a": True}

    def test_prose_around_json(self):
        text = '好的，结果如下：\n{"results": [{"index": 0}]}\n以上是全部内容，希望有帮助。'
        parsed = parse_json_block(text, expect="dict", required_keys=("results",))
        assert parsed.ok is True
        assert parsed.data["results"][0]["index"] == 0

    def test_fenced_with_prose_around_fence(self):
        text = '下面是 JSON：\n```json\n{"slug": "atomic-habits"}\n```\n请查收。'
        parsed = parse_json_block(text, expect="dict", required_keys=("slug",))
        assert parsed.ok is True and parsed.data["slug"] == "atomic-habits"

    def test_brace_in_prose_before_real_json(self):
        text = '注意 {这不是 JSON} 而是说明；真正的结果：{"a": 2}'
        parsed = parse_json_block(text, expect="dict")
        assert parsed.ok is True and parsed.data == {"a": 2}

    def test_fenced_json_wins_over_json_example_in_prose(self):
        # 说明文字里先出现一个合法 JSON 示例，真正的答案在围栏里：必须取围栏内容
        text = (
            '格式示例：{"slug": "example-only"}\n'
            "以下是最终结果：\n```json\n{\"slug\": \"real-answer\"}\n```"
        )
        parsed = parse_json_block(text, expect="dict", required_keys=("slug",))
        assert parsed.ok is True
        assert parsed.data == {"slug": "real-answer"}

    def test_trailing_commas_tolerated(self):
        text = '{"results": [{"index": 0, "score": 80,},],}'
        parsed = parse_json_block(text, expect="dict")
        assert parsed.ok is True
        assert parsed.data == {"results": [{"index": 0, "score": 80}]}
        assert parsed.repaired is True

    def test_truncated_json_repaired(self):
        # 模拟 max_tokens 截断：最后一个对象没写完
        text = '{"results": [{"index": 0, "density_score": 85}, {"index": 1, "density_sc'
        parsed = parse_json_block(text, expect="dict", required_keys=("results",))
        assert parsed.ok is True
        assert parsed.repaired is True
        assert parsed.data["results"][0]["density_score"] == 85

    def test_truncated_after_comma_closes_brackets(self):
        text = '{"slug": "deep-work", "scenarios": ["深度工作时", "专注训练时"'
        parsed = parse_json_block(text, expect="dict", required_keys=("slug",))
        assert parsed.ok is True
        assert parsed.repaired is True
        assert parsed.data["slug"] == "deep-work"

    def test_garbage_returns_error_not_exception(self):
        parsed = parse_json_block("抱歉，我无法完成这个请求。")
        assert parsed.ok is False
        assert parsed.error == "no_json_found"

    def test_broken_json_returns_error_not_exception(self):
        parsed = parse_json_block('{"a": 1, "b": }')
        assert parsed.ok is False
        assert parsed.error == "invalid_json"

    def test_empty_output(self):
        assert parse_json_block("").error == "empty_output"
        assert parse_json_block(None).error == "empty_output"
        assert parse_json_block("   \n").error == "empty_output"

    def test_missing_required_keys(self):
        parsed = parse_json_block('{"foo": 1}', expect="dict", required_keys=("results",))
        assert parsed.ok is False
        assert parsed.error == "schema:missing_keys:results"

    def test_expect_list(self):
        assert parse_json_block("[1, 2, 3]", expect="list").data == [1, 2, 3]
        mismatch = parse_json_block('{"a": 1}', expect="list")
        assert mismatch.ok is False and mismatch.error == "schema:expected_array"

    def test_strip_code_fences_keeps_plain_text(self):
        assert strip_code_fences("no fence") == "no fence"


# ---------------------------------------------------------------------------
# YAML frontmatter：特殊字符可解析回来
# ---------------------------------------------------------------------------

class TestFrontmatter:
    def test_special_chars_roundtrip(self):
        skill = _make_skill(
            name='定价: "锚点" # 策略',
            description=SPECIAL_DESCRIPTION,
        )
        front = _frontmatter(skill.to_markdown())
        assert front["name"] == '定价: "锚点" # 策略'
        assert front["description"] == SPECIAL_DESCRIPTION

    def test_plain_skill_has_no_degraded_marker(self):
        front = _frontmatter(_make_skill().to_markdown())
        assert front["name"] == "价格锚点"
        assert "metadata" not in front

    def test_degraded_marker_in_skill_frontmatter(self):
        skill = _make_skill(
            degraded=True,
            degradation_reason="json_parse_failed:invalid_json",
        )
        markdown = skill.to_markdown()
        front = _frontmatter(markdown)
        assert front["metadata"]["degraded"] is True
        assert front["metadata"]["degraded_reason"] == "json_parse_failed:invalid_json"
        assert "degraded: true" in markdown

    def test_core_skill_md_frontmatter_roundtrip(self):
        metadata_json = json.dumps(
            {
                "slug": "pricing-strategy",
                "description": SPECIAL_DESCRIPTION,
                "category": 'marketing: 定价 # 增长',
                "scenarios": ["给新产品定价时", "做促销方案时"],
            },
            ensure_ascii=False,
        )
        builder = BookSkillBuilder(_FakeClient(metadata_json), "定价策略: 实战 # 手册")
        files = builder.build([_make_skill()], [])

        front = _frontmatter(files["SKILL.md"])
        assert front["name"] == "pricing-strategy"
        assert front["description"] == SPECIAL_DESCRIPTION
        assert front["metadata"]["category"] == "marketing: 定价 # 增长"
        assert front["metadata"]["source"] == "《定价策略: 实战 # 手册》"

    def test_core_skill_md_marks_degraded_skill(self):
        metadata_json = json.dumps(
            {"slug": "s", "description": "d", "category": "c", "scenarios": []},
            ensure_ascii=False,
        )
        builder = BookSkillBuilder(_FakeClient(metadata_json), "Book")
        files = builder.build(
            [_make_skill(degraded=True, degradation_reason="llm_error:TimeoutError")], []
        )
        front = _frontmatter(files["SKILL.md"])
        assert front["metadata"]["degraded"] is True
        assert "llm_error:TimeoutError" in front["metadata"]["degraded_reason"]

    def test_generated_timestamp_is_runtime_utc_iso8601(self):
        metadata_json = json.dumps(
            {"slug": "s", "description": "d", "category": "c"}, ensure_ascii=False
        )
        builder = BookSkillBuilder(_FakeClient(metadata_json), "Book")
        front = _frontmatter(builder.build([_make_skill()], [])["SKILL.md"])

        generated = str(front["metadata"]["generated"])
        stamp = datetime.fromisoformat(generated)
        assert stamp.tzinfo is not None
        assert stamp.utcoffset() == timedelta(0), generated
        assert abs((datetime.now(timezone.utc) - stamp).total_seconds()) < 600
        assert "2026-09-24" not in generated


def test_utc_now_iso_shape():
    stamp = utc_now_iso()
    assert stamp.endswith("+00:00"), stamp
    assert "T" in stamp


# ---------------------------------------------------------------------------
# 降级可见：密度分析 / 技能生成 / metadata.json
# ---------------------------------------------------------------------------

class TestDegradationVisible:
    def test_density_parse_failure_marks_degraded(self):
        analyzer = SemanticDensityAnalyzer(_FakeClient("抱歉，我不能输出 JSON。"), batch_size=5)
        chapters = [_chapter("Chapter 1: A"), _chapter("Chapter 2: B")]

        analyzer.analyze(chapters)

        assert [c.density_score for c in chapters] == [50, 50]
        assert any(item.startswith("density_json:") for item in analyzer.degradations)

    def test_density_fenced_prose_json_is_used(self):
        payload = (
            "分析如下：\n```json\n"
            '{"results": [{"index": 0, "density_score": 88, '
            '"key_concepts": ["定价"], "trigger_scenarios": ["给新品定价时"]}]}\n'
            "```\n完成。"
        )
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A")]

        analyzer.analyze(chapters)

        assert chapters[0].density_score == 88
        assert analyzer.degradations == []

    def test_skill_falls_back_with_marker_when_unparsable(self):
        generator = StandardSkillGenerator(_FakeClient("我无法回答这个问题。"))
        skill = generator.generate([_chapter()])

        assert skill.degraded is True
        assert skill.degradation_reason.startswith("json_parse_failed:")
        assert "degraded: true" in skill.to_markdown()

    def test_skill_parses_fenced_prose_json(self):
        payload = (
            "结果：\n```json\n"
            '{"skill_id": "pricing", "name": "定价", "description": "当定价时使用", '
            '"use_when": ["定价时"], "core_principle": "价值先于价格", '
            '"how_to_execute": "1. 找锚点", "frameworks": [], "decision_rules": [], '
            '"mental_models": [], "common_pitfalls": [], "examples": []}\n'
            "```"
        )
        skill = StandardSkillGenerator(_FakeClient(payload)).generate([_chapter()])

        assert skill.degraded is False
        assert skill.skill_id == "pricing"
        assert skill.name == "定价"

    def test_truncated_skill_json_is_degraded(self):
        payload = (
            '{"skill_id": "pricing", "name": "定价", "description": "当定价时使用", '
            '"use_when": ["定价时"], "core_principle": "价值先于价格", "how_to_exe'
        )
        skill = StandardSkillGenerator(_FakeClient(payload)).generate([_chapter()])

        assert skill.degraded is True
        assert skill.degradation_reason == "json_truncated_repaired"

    def test_llm_exception_is_degraded(self):
        class _BoomClient:
            def invoke(self, messages=None, **kwargs):
                raise TimeoutError("boom")

        skill = StandardSkillGenerator(_BoomClient()).generate([_chapter()])
        assert skill.degraded is True
        assert skill.degradation_reason == "llm_error:TimeoutError"

    def test_metadata_json_exposes_degraded(self, tmp_path):
        pipeline = PDF2SkillsPipeline(
            Path("book.pdf"), tmp_path, "zh", llm_client=_FakeClient("{}")
        )

        pipeline._save_metadata(
            {
                "skills": [
                    _make_skill(degraded=True, degradation_reason="json_parse_failed:invalid_json"),
                    _make_skill(skill_id="clean-one"),
                ],
                "degradations": ["density_json:invalid_json"],
            }
        )

        data = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
        assert data["degraded"] is True
        assert data["skills"][0]["degraded"] is True
        assert data["skills"][0]["degradation_reason"] == "json_parse_failed:invalid_json"
        assert "density_json:invalid_json" in data["degradations"]
        assert "json_parse_failed:invalid_json" in data["degradations"]
        assert "degraded" not in data["skills"][1]

    def test_metadata_json_clean_run_not_degraded(self, tmp_path):
        pipeline = PDF2SkillsPipeline(
            Path("book.pdf"), tmp_path, "zh", llm_client=_FakeClient("{}")
        )

        pipeline._save_metadata({"skills": [_make_skill()]})

        data = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
        assert data["degraded"] is False
        assert data["degradations"] == []


# ---------------------------------------------------------------------------
# 失败 vs 降级；配置化
# ---------------------------------------------------------------------------

def test_empty_chapter_group_raises_explicit_error():
    generator = StandardSkillGenerator(_FakeClient("{}"))
    with pytest.raises(SkillGenerationError):
        generator.generate([])


def test_model_name_comes_from_config(monkeypatch):
    client = _FakeClient('{"skill_id": "x", "name": "n"}')
    monkeypatch.setenv("LLM_MODEL", "unit-test-model")
    assert llm_config.resolve_model_name() == "unit-test-model"

    StandardSkillGenerator(client).generate([_chapter()])
    assert client.calls[-1]["model"] == "unit-test-model"


def test_model_name_default_is_not_hardcoded_in_call_site(monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    client = _FakeClient('{"skill_id": "x", "name": "n"}')

    StandardSkillGenerator(client).generate([_chapter()])

    assert client.calls[-1]["model"] == llm_config.DEFAULT_MODEL_NAME


# ---------------------------------------------------------------------------
# 评审阻塞项回归：B1 schema 校验、B2 密度截断、B3 降级口径、B4 时间格式
# ---------------------------------------------------------------------------

class TestSchemaKeepsScanning:
    """B1：结构不对不能提前终止扫描，也不能静默产出空技能。"""

    def test_schema_mismatch_keeps_scanning_to_later_json(self):
        text = '步骤 [1]：先做 A；最终结果：{"name": "定价", "description": "当定价时使用"}'
        parsed = parse_json_block(text, expect="dict", required_keys=("name", "description"))
        assert parsed.ok is True
        assert parsed.data["name"] == "定价"

    def test_example_fence_then_answer_fence(self):
        text = (
            "示例：\n```json\n{\"skill_id\": \"example-only\"}\n```\n"
            "答案：\n```json\n"
            '{"skill_id": "real", "name": "定价", "description": "当定价时使用"}\n'
            "```"
        )
        parsed = parse_json_block(text, expect="dict", required_keys=("name", "description"))
        assert parsed.ok is True
        assert parsed.data["skill_id"] == "real"

    def test_all_candidates_schema_mismatch_returns_schema_error(self):
        parsed = parse_json_block(
            '{"skills": []}', expect="dict", required_keys=("name", "description")
        )
        assert parsed.ok is False
        assert parsed.error == "schema:missing_keys:name,description"

    def test_empty_object_skill_output_is_degraded(self):
        skill = StandardSkillGenerator(_FakeClient("{}")).generate([_chapter()])

        assert skill.degraded is True
        assert skill.degradation_reason == (
            "json_parse_failed:schema:missing_keys:name,description"
        )

    def test_wrong_shape_skill_output_is_degraded(self):
        skill = StandardSkillGenerator(
            _FakeClient('{"skills": [{"name": "x"}]}')
        ).generate([_chapter()])

        assert skill.degraded is True
        assert "schema:missing_keys" in skill.degradation_reason


class TestDensityTruncationVisible:
    """B2：密度分析消费半截数据必须留痕。"""

    def test_truncated_batch_marks_repaired(self):
        payload = (
            '{"results": [{"index": 0, "density_score": 88, "key_concepts": ["定价"], '
            '"trigger_scenarios": ["给新品定价时"]}, {"index": 1, "density_sc'
        )
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A"), _chapter("Chapter 2: B")]

        analyzer.analyze(chapters)

        assert [c.density_score for c in chapters] == [88, 50]
        assert "density_json_truncated_repaired" in analyzer.degradations

    def test_partial_results_mark_partial(self):
        payload = (
            '{"results": [{"index": 0, "density_score": 88, "key_concepts": ["定价"], '
            '"trigger_scenarios": ["给新品定价时"]},'
        )
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A"), _chapter("Chapter 2: B")]

        analyzer.analyze(chapters)

        assert [c.density_score for c in chapters] == [88, 50]
        assert "density_json_truncated_repaired" in analyzer.degradations
        assert "density_json_partial" in analyzer.degradations

    def test_duplicate_index_marks_partial(self):
        """等长但 index 重复：条目数 == 章节数，靠 index 覆盖判定才能发现问题。

        退回字面 `len(results) < len(batch)` 判定时本条必须变红：第 2 个章节
        没有任何 result 指向它，会静默停在 0 分且不留降级原因。
        """
        payload = (
            '{"results": ['
            '{"index": 0, "density_score": 88, "key_concepts": ["定价"], "trigger_scenarios": ["给新品定价时"]},'
            '{"index": 0, "density_score": 66, "key_concepts": ["定位"], "trigger_scenarios": ["做定位时"]}'
            "]}"
        )
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A"), _chapter("Chapter 2: B")]

        analyzer.analyze(chapters)

        assert [c.density_score for c in chapters] == [66, 50], "未覆盖章节必须落默认分，不能停在 0"
        assert "density_json_partial" in analyzer.degradations

    def test_results_not_list_marks_schema_not_exception(self):
        analyzer = SemanticDensityAnalyzer(_FakeClient('{"results": "oops"}'), batch_size=5)
        chapters = [_chapter("Chapter 1: A")]

        analyzer.analyze(chapters)

        assert chapters[0].density_score == 50
        assert analyzer.degradations == ["density_schema:results_not_list"]


class TestDegradationConsistency:
    """B3/B4：SKILL.md 与 metadata.json 的降级原因、时间格式必须同口径。"""

    def _pipeline(self, tmp_path, client):
        return PDF2SkillsPipeline(
            Path("book.pdf"), tmp_path, "zh", book_title="Book", llm_client=client
        )

    def test_save_results_keeps_same_degradation_reasons(self, tmp_path):
        metadata_json = json.dumps(
            {"slug": "s", "description": "d", "category": "c"}, ensure_ascii=False
        )
        pipeline = self._pipeline(tmp_path, _FakeClient(metadata_json))

        pipeline.save_results(
            {
                "skills": [_make_skill()],
                "degradations": ["density_json:invalid_json"],
                "stages": {},
            }
        )

        front = _frontmatter((tmp_path / "SKILL.md").read_text(encoding="utf-8"))
        metadata = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
        assert "density_json:invalid_json" in front["metadata"]["degraded_reason"]
        assert "density_json:invalid_json" in metadata["degradations"]

    def test_metadata_generated_at_is_utc_iso8601(self, tmp_path):
        pipeline = self._pipeline(tmp_path, _FakeClient("{}"))

        pipeline._save_metadata({"skills": [_make_skill()]})

        metadata = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
        stamp = datetime.fromisoformat(metadata["generated_at"])
        assert stamp.tzinfo is not None
        assert stamp.utcoffset() == timedelta(0), metadata["generated_at"]
        assert abs((datetime.now(timezone.utc) - stamp).total_seconds()) < 600

    def test_book_metadata_call_passes_configured_model(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "unit-test-model")
        client = _FakeClient(json.dumps({"slug": "s", "description": "d"}))

        BookSkillBuilder(client, "Book").build([_make_skill()], [])

        assert client.calls[-1]["model"] == "unit-test-model"


# ---------------------------------------------------------------------------
# 密度结果逐条校验：一条坏数据不能丢弃整批，更不能把流水线带崩
# ---------------------------------------------------------------------------

def _valid_result(index, score=88, concepts=("定价",), scenarios=("给新品定价时",)):
    return {
        "index": index,
        "density_score": score,
        "key_concepts": list(concepts),
        "trigger_scenarios": list(scenarios),
    }


class TestDensityResultRobustness:
    """B5：模型偶尔给出非对象条目 / 非法下标 / 非数值分数。

    旧实现逐条 ``result.get`` 并原样写 density_score：非对象 → AttributeError
    整批丢弃；index 是字符串 → TypeError；分数是 "高" → 原样进 sum()/sorted()，
    Stage 2 的 avg_density 与 Stage 3 的 fuse 直接抛 TypeError，任务在花完
    LLM 成本之后崩掉。
    """

    def test_non_dict_entry_keeps_valid_scores(self):
        payload = json.dumps({"results": [_valid_result(0), "oops"]})
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A"), _chapter("Chapter 2: B")]

        analyzer.analyze(chapters)

        assert [c.density_score for c in chapters] == [88, 50]
        assert "density_result_invalid" in analyzer.degradations
        assert not any(r.startswith("density_exception") for r in analyzer.degradations)

    def test_string_index_is_rejected_not_raised(self):
        payload = json.dumps({"results": [_valid_result("0")]})
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A")]

        analyzer.analyze(chapters)

        assert chapters[0].density_score == 50
        assert "density_result_invalid" in analyzer.degradations
        assert not any(r.startswith("density_exception") for r in analyzer.degradations)

    def test_negative_index_does_not_write_last_chapter(self):
        payload = json.dumps({"results": [_valid_result(-1, score=91)]})
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A"), _chapter("Chapter 2: B")]

        analyzer.analyze(chapters)

        assert [c.density_score for c in chapters] == [50, 50], "负下标不能落到最后一章"
        assert "density_result_invalid" in analyzer.degradations

    def test_non_numeric_score_falls_back_and_keeps_pipeline_alive(self):
        payload = json.dumps(
            {"results": [{"index": 0, "density_score": "高"}, _valid_result(1, score=150)]}
        )
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A"), _chapter("Chapter 2: B")]

        analyzer.analyze(chapters)

        assert [c.density_score for c in chapters] == [50, 100], "越界分数夹到 0-100"
        assert "density_result_invalid" in analyzer.degradations
        # 关键回归：下游求和与排序不能再抛 TypeError
        assert sum(c.density_score for c in chapters) == 150
        assert len(KnowledgeFuser().fuse(chapters)) >= 1

    def test_string_concepts_are_not_split_into_chars(self):
        payload = json.dumps(
            {
                "results": [
                    {
                        "index": 0,
                        "density_score": 88,
                        "key_concepts": "定价",
                        "trigger_scenarios": "给新品定价时",
                    }
                ]
            }
        )
        analyzer = SemanticDensityAnalyzer(_FakeClient(payload), batch_size=5)
        chapters = [_chapter("Chapter 1: A")]

        analyzer.analyze(chapters)

        assert chapters[0].key_concepts == ["定价"]
        assert chapters[0].trigger_scenarios == ["给新品定价时"]


# ---------------------------------------------------------------------------
# 技能字段归一：字符串型数组字段、skill_id 落盘安全
# ---------------------------------------------------------------------------

class TestSkillFieldsNormalized:
    def test_string_use_when_is_wrapped_not_split(self):
        payload = json.dumps(
            {
                "skill_id": "pricing",
                "name": "定价",
                "description": "当定价时使用",
                "use_when": "给新产品定价时",
                "common_pitfalls": "只对比成本",
            }
        )
        skill = StandardSkillGenerator(_FakeClient(payload)).generate([_chapter()])

        assert skill.use_when == ["给新产品定价时"]
        assert skill.common_pitfalls == ["只对比成本"]
        # 逐字符拆开的典型症状：markdown 里出现「- 给」「- 新」这样的条目
        markdown = skill.to_markdown()
        assert "- 给新产品定价时\n" in markdown
        assert "- 给\n" not in markdown

    def test_skill_id_with_slash_is_sanitized(self):
        payload = json.dumps(
            {"skill_id": "Pricing/Anchors v2", "name": "定价", "description": "d"}
        )
        skill = StandardSkillGenerator(_FakeClient(payload)).generate([_chapter()])

        assert skill.skill_id == "pricing-anchors-v2"

    def test_non_ascii_skill_id_falls_back_to_generated_slug(self):
        payload = json.dumps({"skill_id": "定价策略", "name": "定价", "description": "d"})
        skill = StandardSkillGenerator(_FakeClient(payload)).generate([_chapter()])

        assert re.fullmatch(r"skill-[0-9a-f]{8}", skill.skill_id), skill.skill_id

    def test_sanitized_skill_id_saves_without_nested_path(self, tmp_path):
        payload = json.dumps(
            {"skill_id": "Pricing/Anchors v2", "name": "定价", "description": "d"}
        )
        skill = StandardSkillGenerator(_FakeClient(payload)).generate([_chapter()])

        pipeline = PDF2SkillsPipeline(
            Path("book.pdf"),
            tmp_path,
            "zh",
            book_title="Book",
            llm_client=_FakeClient(
                json.dumps({"slug": "s", "description": "d", "category": "c"})
            ),
        )
        # 旧行为：skill_id 带斜杠 → chapters/01-定价/策略.md → FileNotFoundError
        pipeline.save_results({"skills": [skill], "degradations": [], "stages": {}})

        assert (tmp_path / "chapters" / f"01-{skill.skill_id}.md").exists()


# ---------------------------------------------------------------------------
# 构造注入：测试直接传假 client，不再靠 object.__new__ 绕开初始化
# ---------------------------------------------------------------------------

def test_pipeline_accepts_injected_llm_client(tmp_path):
    client = _FakeClient("{}")

    pipeline = PDF2SkillsPipeline(Path("book.pdf"), tmp_path, "zh", llm_client=client)

    assert pipeline.llm_client is client


def test_pipeline_default_uses_get_llm_client(tmp_path, monkeypatch):
    sentinel = object()
    monkeypatch.setattr(pdf_to_skills, "_get_llm_client", lambda ctx: sentinel)

    pipeline = PDF2SkillsPipeline(Path("book.pdf"), tmp_path, "zh")

    assert pipeline.llm_client is sentinel
