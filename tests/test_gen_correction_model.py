import pytest

from maica.maica_utils import MaicaResponseWarning
from maica.maica_utils.gcm import GenCorrectionModel


class StringResult(GenCorrectionModel):
    result: str


class OptionalStringResult(GenCorrectionModel):
    result: str | None


class IntegerResult(GenCorrectionModel):
    result: int


class MultiFieldResult(GenCorrectionModel):
    result: str
    reason: str


class DefaultIntegerResult(GenCorrectionModel):
    result: int

    _default_resp = {"result": 0}


class TriggerResult(GenCorrectionModel):
    requested: bool
    operation: str | None


class ConclusionResult(GenCorrectionModel):
    conclusion: str | None


class PoemResult(GenCorrectionModel):
    is_poem: bool
    confidence: float


class DefaultConclusionResult(GenCorrectionModel):
    conclusion: str | None

    _default_resp = {"conclusion": None}


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("plain text", "plain text"),
        ('"JSON string"', "JSON string"),
        ("```\nfenced text\n```", "fenced text"),
    ],
)
def test_single_string_field_accepts_plain_llm_output(
    output: str,
    expected: str,
) -> None:
    assert StringResult.model_validate_json(output).result == expected


def test_single_optional_string_field_accepts_plain_llm_output() -> None:
    assert OptionalStringResult.model_validate_json("plain text").result == "plain text"


@pytest.mark.parametrize("model", [IntegerResult, MultiFieldResult])
def test_plain_llm_output_without_default_raises_response_warning(
    model: type[GenCorrectionModel],
) -> None:
    with pytest.raises(MaicaResponseWarning, match="expected JSON object could not be recovered"):
        model.model_validate_json("plain text")


def test_plain_llm_output_uses_default_response_for_non_string_shape() -> None:
    result = DefaultIntegerResult.model_validate_json("plain text")

    assert result.result == 0


@pytest.mark.parametrize(
    ("model", "output", "expected"),
    [
        (
            TriggerResult,
            '{"properties":{"requested":true,"operation":"播放音乐"}}',
            {"requested": True, "operation": "播放音乐"},
        ),
        (
            TriggerResult,
            '{"result":{"requested":true,"operation":"播放音乐"}}',
            {"requested": True, "operation": "播放音乐"},
        ),
        (
            ConclusionResult,
            '{"response":{"final_answer":"{\\"conclusion\\":\\"周一闭馆。\\"}"}}',
            {"conclusion": "周一闭馆。"},
        ),
        (
            ConclusionResult,
            '示例：{"conclusion":"周一闭馆。"}\n最终答案：```json\n'
            '{"conclusion":"图书馆周一闭馆。"}\n```',
            {"conclusion": "图书馆周一闭馆。"},
        ),
        (
            PoemResult,
            '{"properties":{"is_poem":{"type":"boolean","value":true},'
            '"confidence":{"type":"number","value":0.95}}}',
            {"is_poem": True, "confidence": 0.95},
        ),
        (
            TriggerResult,
            '<think>先检查每个字段，再决定结果。</think>\n'
            '{"requested":true,"operation":"播放音乐"}',
            {"requested": True, "operation": "播放音乐"},
        ),
        (
            TriggerResult,
            '{"reasoning":"模型的内部分析。",'
            '"final":{"requested":true,"operation":"播放音乐"}}',
            {"requested": True, "operation": "播放音乐"},
        ),
        (
            ConclusionResult,
            '{"conclusion":"图书馆周一闭馆。","analysis":"内部推理"}',
            {"conclusion": "图书馆周一闭馆。"},
        ),
        (
            ConclusionResult,
            '{"answer":"图书馆周一闭馆。"}',
            {"conclusion": "图书馆周一闭馆。"},
        ),
    ],
)
def test_repairs_nested_wrappers_templates_and_reasoning(
    model: type[GenCorrectionModel],
    output: str,
    expected: dict,
) -> None:
    assert model.model_validate_json(output).model_dump() == expected


def test_reasoning_only_output_is_not_returned_as_a_string_answer() -> None:
    for output in (
        "<think>我应该先考虑用户的问题。</think>",
        "Let me think through this carefully. First, I should review the prompt.",
        "我需要先分析一下用户的问题。",
        '{"result":"Let me think through this carefully."}',
    ):
        with pytest.raises(MaicaResponseWarning):
            StringResult.model_validate_json(output)


def test_plain_text_field_does_not_accept_an_echoed_schema_template() -> None:
    output = 'Please return JSON with {"properties":{"result":{"type":"string"}}}.'

    with pytest.raises(MaicaResponseWarning):
        StringResult.model_validate_json(output)


def test_schema_without_any_answer_value_uses_default_instead_of_schema_text() -> None:
    schema_echo = (
        '{"properties":{"conclusion":{"anyOf":[{"type":"string"},'
        '{"type":"null"}],"description":"the conclusion"}},'
        '"required":["conclusion"],"type":"object"}'
    )

    assert DefaultConclusionResult.model_validate_json(schema_echo).conclusion is None


def test_scalar_schema_description_is_not_accepted_as_an_answer() -> None:
    schema_echo = '{"type":"object","properties":{"conclusion":"string"}}'

    assert DefaultConclusionResult.model_validate_json(schema_echo).conclusion is None


def test_schema_echo_with_scalar_answer_values_is_repaired() -> None:
    output = (
        '{"type":"object","properties":'
        '{"requested":true,"operation":"播放音乐"},"required":["requested","operation"]}'
    )

    assert TriggerResult.model_validate_json(output).model_dump() == {
        "requested": True,
        "operation": "播放音乐",
    }


def test_scalar_json_value_can_fill_a_single_typed_field() -> None:
    assert IntegerResult.model_validate_json("42").result == 42


def test_python_style_dict_and_trailing_comma_are_repaired() -> None:
    output = "prefix {'requested': True, 'operation': 'play music',} suffix"

    result = TriggerResult.model_validate_json(output)

    assert result.model_dump() == {"requested": True, "operation": "play music"}
