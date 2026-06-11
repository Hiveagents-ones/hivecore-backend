"""Unit tests for ``ContainerOrchestrator._parse_aa_proposal``.

Covers extraction of a requirement-change proposal from Claude Code's text
output and normalization to the schema ``confirm_proposal`` expects —
especially coercing the malformed shapes GLM-4.7 used to emit (action="modify",
invented field names) into the canonical ``create/update/cancel/keep`` form.
"""
from orchestration.container_orchestrator import ContainerOrchestrator

parse = ContainerOrchestrator._parse_aa_proposal


def test_fenced_json_glm_malformed_is_normalized():
    # GLM-style malformed change: action='modify' (illegal enum) + invented
    # fields target/current_value/new_value instead of new_content.
    text = (
        "我来帮你改。\n```json\n"
        '{"explanation":"把主色调改成蓝色","changes":['
        '{"action":"modify","target":"主色调","current_value":"当前",'
        '"new_value":"蓝色","priority":"high"}]}\n```\n完成。'
    )
    out = parse(text)
    assert out is not None
    assert out["explanation"] == "把主色调改成蓝色"
    assert len(out["changes"]) == 1
    ch = out["changes"][0]
    assert ch["action"] == "update"        # modify -> update
    assert ch["requirement_id"] is None     # missing -> null
    assert ch["new_content"] == "蓝色"      # new_value -> new_content


def test_bare_object_without_fence():
    out = parse('{"explanation":"x","changes":[{"action":"keep"}]}')
    assert out is not None
    assert out["changes"][0]["action"] == "keep"


def test_last_fenced_block_wins():
    text = (
        "```json\n{\"explanation\":\"first\",\"changes\":[]}\n```\n"
        "```json\n{\"explanation\":\"second\",\"changes\":["
        "{\"action\":\"create\",\"requirement_id\":null,"
        "\"new_content\":\"新需求\"}]}\n```"
    )
    out = parse(text)
    assert out["explanation"] == "second"
    assert out["changes"][0]["action"] == "create"
    assert out["changes"][0]["new_content"] == "新需求"


def test_action_aliases_coerced():
    text = (
        '{"explanation":"e","changes":['
        '{"action":"add","requirement_id":null,"new_content":"a"},'
        '{"action":"delete","requirement_id":5,"reason":"不要了"},'
        '{"action":"update","requirement_id":3,"new_content":"u"}]}'
    )
    out = parse(text)
    assert [c["action"] for c in out["changes"]] == ["create", "cancel", "update"]
    assert out["changes"][1]["requirement_id"] == 5
    assert out["changes"][1]["reason"] == "不要了"


def test_unknown_action_defaults_to_update():
    out = parse(
        '{"explanation":"e","changes":[{"action":"frobnicate","new_content":"x"}]}'
    )
    assert out["changes"][0]["action"] == "update"


def test_delivery_standards_normalized():
    text = (
        '{"explanation":"e","changes":[{"action":"create",'
        '"requirement_id":null,"new_content":"c",'
        '"new_delivery_standards":["a","b"]}]}'
    )
    out = parse(text)
    assert out["changes"][0]["new_delivery_standards"] == ["a", "b"]


def test_non_int_requirement_id_becomes_null():
    out = parse(
        '{"explanation":"e","changes":[{"action":"update",'
        '"requirement_id":"REQ-7","new_content":"x"}]}'
    )
    assert out["changes"][0]["requirement_id"] is None


def test_no_json_returns_none():
    assert parse("这里完全没有 JSON。") is None
    assert parse("") is None


def test_empty_changes_with_explanation_is_kept():
    out = parse('{"explanation":"暂无需要变更","changes":[]}')
    assert out is not None
    assert out["explanation"] == "暂无需要变更"
    assert out["changes"] == []
