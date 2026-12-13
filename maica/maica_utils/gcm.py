"""Repair common structured-output mistakes from weak JSON-mode providers."""

import ast
import json
import re
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError


_FENCE_RE = re.compile(r"^\s*```[^\r\n]*\s*\r?\n?(.*?)\r?\n?\s*```\s*$", re.S)
_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.I | re.S)
_UNCLOSED_THINK_RE = re.compile(r"<think\b[^>]*>.*$", re.I | re.S)
_ANSWER_PREFIX_RE = re.compile(r"^\s*(?:final\s+answer|answer|最终答案|答案)\s*[:：]\s*", re.I)
_REASONING_PREFIX_RE = re.compile(
    r"^\s*(?:analysis|reasoning|thoughts?|chain\s+of\s+thought|"
    r"let\s+me\s+think|let['’]s\s+think|i\s+need\s+to\s+(?:think|analyze|reason)|"
    r"思考过程|思考|推理过程|推理|分析(?:一下)?|让我(?:先)?想想|"
    r"我需要先(?:分析|思考)(?:一下)?|我来(?:分析|思考)(?:一下)?|"
    r"首先我需要(?:分析|思考)(?:一下)?)\s*[:：，。.!?]?\s*",
    re.I,
)
_REASONING_VALUE_RE = re.compile(
    r"^\s*(?:analysis|reasoning|thoughts?|chain\s+of\s+thought)\s*[:：]|"
    r"^\s*(?:let\s+me\s+(?:think|analyze)|let['’]s\s+(?:think|analyze)|"
    r"i\s+(?:need|should)\s+to\s+(?:think|analyze|reason)|we\s+need\s+to\s+think|"
    r"思考过程|推理过程|让我(?:先)?想想|我需要先(?:分析|思考)|"
    r"我来(?:分析|思考)|首先我需要(?:分析|思考))",
    re.I,
)
_REASONING_TRIGGER_RE = re.compile(
    r"<think\b|analysis\s*[:：]|reasoning\s*[:：]|thoughts?\s*[:：]|"
    r"let\s+me\s+(?:think|analyze)|let['’]s\s+(?:think|analyze)|"
    r"i\s+(?:need|should)\s+to\s+(?:think|analyze|reason)|we\s+need\s+to\s+think|"
    r"思考过程|推理过程|让我(?:先)?想想|我需要先(?:分析|思考)|我来(?:分析|思考)|首先我需要(?:分析|思考)",
    re.I,
)
_SCHEMA_MARKER_RE = re.compile(
    r"(?:\"(?:properties|required|additionalProperties|json_schema)\"\s*:|"
    r"json\s+schema|json\s+object|\{\{\s*[\w.]+\s*\}\})",
    re.I,
)
_WRAPPER_KEYS = {
    "answer", "arguments", "completion", "content", "data", "final",
    "final_answer", "json", "object", "output", "parsed", "payload",
    "properties", "response", "result", "structured_output", "value",
}
_REASONING_KEYS = {
    "analysis", "commentary", "explanation", "reason", "reasoning",
    "thought", "thoughts", "thinking",
}
_SCHEMA_KEYS = {
    "$defs", "$ref", "additionalProperties", "anyOf", "default", "description",
    "enum", "items", "maximum", "minimum", "properties", "required", "title", "type",
}
_SCHEMA_ENVELOPE_KEYS = {"$defs", "$schema", "additionalProperties", "required", "title", "type"}


class GenCorrectionModel(BaseModel):
    """Pydantic model with conservative repairs for malformed LLM output."""

    model_config = ConfigDict(extra="forbid")

    _default_resp: ClassVar[dict[str, Any] | None] = None
    _max_candidates: ClassVar[int] = 48
    _max_depth: ClassVar[int] = 5

    @classmethod
    def model_validate_json[T](
        cls: type[T],
        json_data: str | bytes,
        *,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> T:
        """Validate normally, then extract a schema-matching result if needed."""
        raw = json_data.decode("utf-8", errors="replace") if isinstance(json_data, bytes) else json_data

        # Reasoning tags can appear inside an otherwise valid JSON string field.
        # Prefer the answer outside those tags before accepting that text as data.
        if _THINK_BLOCK_RE.search(raw) or _UNCLOSED_THINK_RE.search(raw):
            try:
                repaired = cls._repair_json(raw, strict=strict, **kwargs)
                return super().model_validate(repaired, strict=strict, **kwargs)
            except Exception:
                pass

        validation_error: Exception
        try:
            validated = super().model_validate_json(json_data, strict=strict, **kwargs)
        except ValidationError as error:
            validation_error = error
        else:
            if not _REASONING_TRIGGER_RE.search(raw) or not cls._contains_reasoning_content(validated):
                return validated
            validation_error = ValueError("LLM response contains reasoning text in a result field")

        from .maica_utils import MaicaResponseWarning, MsgType, sync_messenger

        sync_messenger(
            info=f"Validation failed for LLM response: {validation_error}, trying GCM repairs",
            type=MsgType.DEBUG,
        )

        try:
            repaired = cls._repair_json(raw, strict=strict, **kwargs)
            return super().model_validate(repaired, strict=strict, **kwargs)
        except Exception as repair_error:
            if cls._default_resp is not None:
                sync_messenger(
                    info=f"GCM repairs still failed for LLM response: {repair_error}, returning default",
                    type=MsgType.WARN,
                )
                return super().model_validate(cls._default_resp, strict=strict, **kwargs)

            raise MaicaResponseWarning(
                f"GCM repairs failed for LLM response: {repair_error}; "
                f"expected JSON object could not be recovered, no default provided"
            ) from validation_error

    @classmethod
    def _repair_json(
        cls,
        raw: str | bytes,
        *,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Find the most complete candidate that validates against this model."""
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        text = cls._remove_reasoning(text).strip()
        if not text:
            raise ValueError("LLM output contains no answer after removing reasoning")

        fence_match = _FENCE_RE.fullmatch(text)
        if fence_match:
            text = fence_match.group(1).strip()

        roots = cls._parse_roots(text)
        candidates: list[tuple[int, int, dict[str, Any]]] = []
        seen: set[tuple[int, str]] = set()

        def add_candidate(position: int, depth: int, value: Any) -> None:
            if len(candidates) >= cls._max_candidates or depth > cls._max_depth:
                return

            if isinstance(value, dict):
                normalized = cls._repair_schema_echo(value)
                field_names = cls._input_field_names()
                normalized_field_names = {name.casefold() for name in field_names}
                extra_keys = {str(key).casefold() for key in normalized} - normalized_field_names
                if extra_keys and extra_keys <= _REASONING_KEYS:
                    normalized = {
                        key: item
                        for key, item in normalized.items()
                        if str(key).casefold() in normalized_field_names
                    }
                if normalized:
                    try:
                        marker = (position, json.dumps(normalized, sort_keys=True, default=str))
                    except (TypeError, ValueError):
                        marker = (position, repr(normalized))
                    if marker not in seen:
                        seen.add(marker)
                        candidates.append((position, depth, normalized))

                for key, nested in value.items():
                    if str(key).casefold() not in _WRAPPER_KEYS:
                        continue
                    if (
                        str(key).casefold() == "properties"
                        and {str(item).casefold() for item in value}.intersection(_SCHEMA_ENVELOPE_KEYS)
                    ):
                        continue
                    nested_roots = cls._parse_roots(nested)
                    if not nested_roots and isinstance(nested, str) and len(cls.model_fields) == 1:
                        plain_text = cls._plain_text_candidate(nested)
                        if plain_text is not None:
                            nested_roots = [(position, {next(iter(cls.model_fields)): plain_text})]
                    for nested_position, nested_value in nested_roots:
                        add_candidate(max(position, nested_position), depth + 1, nested_value)

            elif isinstance(value, list):
                for nested in value:
                    if isinstance(nested, (dict, str, list)):
                        for nested_position, nested_value in cls._parse_roots(nested):
                            add_candidate(max(position, nested_position), depth + 1, nested_value)

            elif isinstance(value, str):
                for nested_position, nested_value in cls._parse_roots(value):
                    add_candidate(max(position, nested_position), depth + 1, nested_value)

        for position, root in roots:
            add_candidate(position, 0, root)

        field_count = len(cls.model_fields)
        if field_count == 1:
            field_name = next(iter(cls.model_fields))
            if not roots:
                plain_text = cls._plain_text_candidate(text)
                if plain_text is not None:
                    candidates.append((-1, 0, {field_name: plain_text}))

            # Some providers return the value itself when the schema has one field.
            for position, root in roots:
                if not isinstance(root, dict):
                    candidates.append((position, 0, {field_name: root}))

        if not candidates:
            raise ValueError("LLM output contains no object matching the response model")

        candidates.sort(
            key=lambda item: (len(item[2]), item[0], -item[1]),
            reverse=True,
        )
        last_error: Exception | None = None
        for _, _, candidate in candidates:
            try:
                validated = cls.model_validate(candidate, strict=strict, **kwargs)
            except (ValidationError, TypeError, ValueError) as error:
                last_error = error
            else:
                if cls._contains_reasoning_content(validated):
                    last_error = ValueError("candidate contains reasoning text in a result field")
                else:
                    return candidate

        raise ValueError(f"No extracted response passed validation: {last_error}")

    @classmethod
    def _parse_roots(cls, value: Any) -> list[tuple[int, Any]]:
        """Parse complete JSON/Python values and balanced embedded objects."""
        if not isinstance(value, str):
            return [(0, value)]

        text = value.strip()
        if not text:
            return []

        roots: list[tuple[int, Any]] = []
        try:
            roots.append((0, json.loads(text)))
        except (json.JSONDecodeError, TypeError):
            try:
                roots.append((0, ast.literal_eval(text)))
            except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
                pass

        decoder = json.JSONDecoder()
        position = 0
        attempts = 0
        while attempts < cls._max_candidates:
            object_start = text.find("{", position)
            array_start = text.find("[", position)
            starts = [start for start in (object_start, array_start) if start >= 0]
            if not starts:
                break
            start = min(starts)
            attempts += 1
            try:
                parsed, end = decoder.raw_decode(text, start)
            except json.JSONDecodeError:
                position = start + 1
                continue
            roots.append((start, parsed))
            position = max(end, start + 1)

        for start, _end, fragment in cls._balanced_blocks(text):
            try:
                parsed = json.loads(fragment)
            except json.JSONDecodeError:
                try:
                    parsed = ast.literal_eval(fragment)
                except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
                    continue
            roots.append((start, parsed))

        unique: dict[tuple[int, str], Any] = {}
        for start, parsed in roots:
            try:
                key = (start, json.dumps(parsed, sort_keys=True, default=str))
            except (TypeError, ValueError):
                key = (start, repr(parsed))
            unique[key] = parsed
        return [(start, parsed) for (start, _), parsed in unique.items()]

    @staticmethod
    def _balanced_blocks(text: str):
        """Yield top-level brace/bracket blocks without regex-based brace matching."""
        stack: list[str] = []
        start = -1
        quote: str | None = None
        escaped = False
        pairs = {"{": "}", "[": "]"}

        for index, char in enumerate(text):
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
                continue

            if char in "\"'" and stack:
                quote = char
            elif char in pairs:
                if not stack:
                    start = index
                stack.append(pairs[char])
            elif char in "}]" and stack:
                if char != stack[-1]:
                    stack.clear()
                    start = -1
                else:
                    stack.pop()
                    if not stack:
                        yield start, index + 1, text[start:index + 1]
                        start = -1

    @classmethod
    def _repair_schema_echo(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Unwrap ``properties`` values, including values beside schema metadata."""
        field_names = cls._input_field_names()
        if any(name in data for name in field_names):
            return data

        properties = data.get("properties")
        if not isinstance(properties, dict):
            return data

        schema_envelope = bool(
            {str(key).casefold() for key in data}.intersection(_SCHEMA_ENVELOPE_KEYS)
        )
        values: dict[str, Any] = {}
        for name in field_names:
            if name not in properties:
                continue
            value = properties[name]
            if isinstance(value, dict):
                if "value" in value:
                    value = value["value"]
                elif set(value).intersection(_SCHEMA_KEYS):
                    continue
            elif schema_envelope and isinstance(value, str):
                field = cls.model_fields.get(name)
                description = field.description if field else None
                if cls._is_schema_placeholder(value, description):
                    continue
            values[name] = value

        if values:
            return values
        return data if schema_envelope else properties

    @classmethod
    def _input_field_names(cls) -> set[str]:
        names: set[str] = set()
        for name, field in cls.model_fields.items():
            names.add(name)
            if field.alias:
                names.add(field.alias)
            if isinstance(field.validation_alias, str):
                names.add(field.validation_alias)
        return names

    @staticmethod
    def _is_schema_placeholder(value: str, description: str | None) -> bool:
        value = value.strip().casefold()
        placeholders = {
            "...", "answer", "boolean", "integer", "number", "object", "string", "text",
            "your answer", "your response", "答案", "你的回答", "你的结论", "待填写",
        }
        if value in placeholders:
            return True
        if description and value == description.strip().casefold():
            return True
        return bool(re.fullmatch(r"<[^>]+>|\{[A-Za-z_][A-Za-z0-9_]*\}", value))

    @staticmethod
    def _remove_reasoning(text: str) -> str:
        text = _THINK_BLOCK_RE.sub("\n", text)
        return _UNCLOSED_THINK_RE.sub("", text)

    @staticmethod
    def _plain_text_candidate(text: str) -> str | None:
        candidate = text.strip()
        fence_match = _FENCE_RE.fullmatch(candidate)
        if fence_match:
            candidate = fence_match.group(1).strip()

        candidate = _ANSWER_PREFIX_RE.sub("", candidate, count=1).strip()
        if not candidate or _REASONING_PREFIX_RE.match(candidate):
            return None
        if _SCHEMA_MARKER_RE.search(candidate):
            return None

        return candidate

    @staticmethod
    def _contains_reasoning_content(value: Any, depth: int = 0) -> bool:
        if depth > 5:
            return False
        if isinstance(value, BaseModel):
            return any(
                GenCorrectionModel._contains_reasoning_content(
                    getattr(value, field_name),
                    depth + 1,
                )
                for field_name in type(value).model_fields
            )
        if isinstance(value, str):
            return bool(_THINK_BLOCK_RE.search(value) or _UNCLOSED_THINK_RE.search(value)) or bool(
                _REASONING_VALUE_RE.match(value)
            )
        if isinstance(value, dict):
            return any(GenCorrectionModel._contains_reasoning_content(item, depth + 1) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(GenCorrectionModel._contains_reasoning_content(item, depth + 1) for item in value)
        return False
