"""LLM 文本输出的 JSON 解析。

模型返回的「JSON」经常夹带代码围栏、前后说明文字、尾随逗号，甚至被
max_tokens 截断。容错集中在这里，调用方统一拿 `ParseResult` 决定是「降级」
还是「失败」，不再各自裸切片 `text[find('{'):rfind('}')]` + `json.loads`。

失败不抛异常：`ok=False` 且 `error` 是可检索的短原因串。
"""

import json
import re
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence

# 最多尝试的 JSON 起始符个数（防止长文本里全是 `{` 时做无谓的 O(n^2) 扫描）
_MAX_STARTS = 8
# 截断修复时最多回看的末尾字符数
_MAX_REPAIR_LOOKBACK = 500
# 截断修复的候选截断点上限
_MAX_REPAIR_CUTS = 5

_FENCE_RE = re.compile(r"```[^\n`]*\n?(.*?)(?:```|\Z)", re.S)


@dataclass(frozen=True)
class ParseResult:
    """解析结果。

    ok=True 时 data 为解析出的对象；ok=False 时 error 说明原因
    （empty_output / no_json_found / invalid_json / schema:*）。
    repaired=True 表示解析成功但动过文本（去尾随逗号或补全截断括号），
    内容可能不完整，调用方应视为降级。
    """

    data: Any = None
    ok: bool = False
    error: Optional[str] = None
    repaired: bool = False


def strip_code_fences(text: str) -> str:
    """剥离 ``` 围栏，返回围栏内文本；没有围栏时原样返回。

    多个围栏块按顺序拼接；围栏未闭合时也会取到剩余内容。
    """
    if "```" not in text:
        return text
    blocks = [match.group(1) for match in _FENCE_RE.finditer(text)]
    content = "\n".join(block for block in blocks if block.strip())
    return content if content.strip() else text


def parse_json_block(
    text: Any,
    expect: Optional[str] = None,
    required_keys: Sequence[str] = (),
) -> ParseResult:
    """从 LLM 文本里取出最外层 JSON 并解析。

    Args:
        text: LLM 返回的原始文本（可为 None / 非字符串）。
        expect: "dict" 或 "list"，限定最外层类型；None 不限。
        required_keys: 要求 dict 里必须出现的键，缺失时返回 schema 错误。

    Returns:
        ParseResult，失败不抛异常。
    """
    if not isinstance(text, str) or not text.strip():
        return ParseResult(error="empty_output")

    sources = []
    fenced = strip_code_fences(text)
    if fenced.strip():
        sources.append(fenced)
    if text.strip() not in {source.strip() for source in sources}:
        sources.append(text)

    first_error = None
    schema_error = None
    for source in sources:
        for start in _start_positions(source):
            parsed = _parse_from(source, start, expect, required_keys)
            if parsed.ok:
                return parsed
            # JSON 本身合法但结构/字段不对：记下来继续扫后面的起点——
            # 前面的 `[1]`、围栏里的示例块都可能先被扫到，答案在后面
            if parsed.error and parsed.error.startswith("schema:"):
                if schema_error is None:
                    schema_error = parsed.error
                continue
            if first_error is None:
                first_error = parsed.error

    return ParseResult(error=schema_error or first_error or "no_json_found")


def _start_positions(text: str) -> List[int]:
    """按出现顺序返回 `{` / `[` 的位置（最多 _MAX_STARTS 个）。"""
    positions = []
    for idx, ch in enumerate(text):
        if ch in "{[":
            positions.append(idx)
            if len(positions) >= _MAX_STARTS:
                break
    return positions


def _parse_from(
    text: str,
    start: int,
    expect: Optional[str],
    required_keys: Sequence[str],
) -> ParseResult:
    """从 start 开始尝试解析一个 JSON 值（必要时补全截断、去尾随逗号）。"""
    end = _balanced_end(text, start)
    candidates = []
    if end is not None:
        candidates.append((text[start:end], False))
    else:
        for repaired_text in _truncated_candidates(text[start:]):
            candidates.append((repaired_text, True))

    schema_error = None
    for raw, truncated in candidates:
        deduped = _strip_trailing_commas(raw)
        variants = [(raw, truncated)]
        if deduped != raw:
            variants.append((deduped, True))
        for candidate, changed in variants:
            try:
                data = json.loads(candidate)
            except (json.JSONDecodeError, ValueError):
                continue
            error = _validate(data, expect, required_keys)
            if error:
                # 结构不符不代表这段文本没救：还有其它补全变体/起点可试
                if schema_error is None:
                    schema_error = error
                continue
            return ParseResult(data=data, ok=True, repaired=changed)

    if schema_error:
        return ParseResult(error=schema_error)
    return ParseResult(error="invalid_json")


def _validate(
    data: Any,
    expect: Optional[str],
    required_keys: Sequence[str],
) -> Optional[str]:
    """校验最外层类型与必需键，返回错误串或 None。"""
    if expect == "dict" and not isinstance(data, dict):
        return "schema:expected_object"
    if expect == "list" and not isinstance(data, list):
        return "schema:expected_array"
    missing = [
        key for key in required_keys
        if not isinstance(data, dict) or key not in data
    ]
    if missing:
        return "schema:missing_keys:" + ",".join(missing)
    return None


def _balanced_end(text: str, start: int) -> Optional[int]:
    """返回 start 处开始的括号结构闭合后的下标；不闭合或不配对时返回 None。"""
    stack: List[str] = []
    in_string = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in "}]":
            if not stack or stack.pop() != ch:
                return None
            if not stack:
                return idx + 1
    return None


def _truncated_candidates(fragment: str) -> List[str]:
    """为被截断的 JSON 生成若干补全候选（从末尾逐步回退到结构分隔符）。"""
    cuts = [len(fragment)]
    for idx in range(len(fragment) - 1, -1, -1):
        if len(fragment) - idx > _MAX_REPAIR_LOOKBACK:
            break
        if fragment[idx] in ",{[":
            cuts.append(idx + 1)
            if len(cuts) >= _MAX_REPAIR_CUTS:
                break
    return [_close_open_structures(fragment[:cut]) for cut in cuts]


def _close_open_structures(fragment: str) -> str:
    """补全片段里未闭合的字符串与括号，并去掉悬空的尾随逗号。"""
    stack: List[str] = []
    in_string = False
    escaped = False
    for ch in fragment:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in "}]":
            if stack:
                stack.pop()

    body = fragment
    if in_string:
        # 末尾是悬空的反斜杠时先去掉，避免把转义后的引号当闭合
        if body.endswith("\\") and not body.endswith("\\\\"):
            body = body[:-1]
        body += '"'
    body = _strip_trailing_commas(body.rstrip())
    return body + "".join(reversed(stack))


def _strip_trailing_commas(text: str) -> str:
    """去掉对象/数组闭合括号前的尾随逗号（字符串内的逗号不动）。"""
    out: List[str] = []
    in_string = False
    escaped = False
    idx = 0
    while idx < len(text):
        ch = text[idx]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            idx += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            idx += 1
            continue
        if ch == ",":
            lookahead = idx + 1
            while lookahead < len(text) and text[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead < len(text) and text[lookahead] in "}]":
                idx = lookahead
                continue
        out.append(ch)
        idx += 1
    return "".join(out)
