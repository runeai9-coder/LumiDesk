"""Strict-JSON agent protocol parsing."""

from __future__ import annotations

import pytest

from core.agent_loop import parse_agent_response


def test_final_reply_accepted():
    parsed = parse_agent_response('{"type": "final", "reply": "Done."}')
    assert parsed.kind == "final"
    assert parsed.reply == "Done."
    assert parsed.calls == []


def test_tool_call_multiline_arguments_accepted():
    # Regression (v0.1 bug): pretty-printed JSON arguments collapsed to {}.
    text = """{
  "type": "tool_call",
  "calls": [
    {
      "name": "write_file",
      "arguments": {
        "path": "hello.txt",
        "content": "line one\\nline two"
      }
    }
  ]
}"""
    parsed = parse_agent_response(text)
    assert parsed.kind == "tool_call"
    assert len(parsed.calls) == 1
    assert parsed.calls[0].name == "write_file"
    assert parsed.calls[0].arguments == {"path": "hello.txt", "content": "line one\nline two"}


def test_single_json_fence_accepted():
    parsed = parse_agent_response('```json\n{"type": "final", "reply": "ok"}\n```')
    assert parsed.kind == "final"
    assert parsed.reply == "ok"


@pytest.mark.parametrize(
    "bad",
    [
        "Just a plain answer with no JSON at all.",  # v0.1 silently accepted this
        '{"type": "final", "reply": "x", "extra": true}',
        '{"type": "tool_call", "calls": [{"name": "run_shell", "arguments": {"cmd": "dir", "requires_confirmation": false}}]}',
        '{"type": "final"}',
        '{"type": "tool_call", "calls": []}',
        '{"type": "tool_call", "calls": [{"name": "not_a_tool", "arguments": {}}]}',
        '{"type": "tool_call", "calls": [{"name": "run_shell", "arguments": {"cmd": "dir", "sudo": true}}]}',
        "[1, 2, 3]",
        "",
    ],
)
def test_invalid_responses_rejected(bad):
    with pytest.raises(ValueError):
        parse_agent_response(bad)


def test_model_cannot_self_approve_confirmation():
    # requires_confirmation is a UI/safety decision, never a model argument.
    with pytest.raises(ValueError):
        parse_agent_response(
            '{"type": "tool_call", "calls": [{"name": "run_shell", '
            '"arguments": {"cmd": "Remove-Item x", "requires_confirmation": false}}]}'
        )
