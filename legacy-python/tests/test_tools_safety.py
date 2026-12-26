"""Tool safety: shell classification, schema validation, confirmation gate."""

from __future__ import annotations

from core.tools import ToolBox, classify_shell_command, validate_tool_arguments


def test_hard_denied_commands():
    for command in (
        "format C:",
        "format /q D:",
        "diskpart",
        "bcdedit /set testsigning on",
        "mkfs.ext4 /dev/sda1",
        "vssadmin delete shadows /all",
        "Set-MpPreference -DisableRealtimeMonitoring $true",
    ):
        assessment = classify_shell_command(command)
        assert assessment.level == "denied", command
        assert assessment.denied is True


def test_confirmation_required_commands():
    for command in (
        "Remove-Item -Recurse C:\\temp\\old",
        "del important.txt",
        "taskkill /IM notepad.exe",
        "shutdown /s /t 0",
        "reg delete HKCU\\Software\\Thing /f",
        "Set-Content -Path a.txt -Value x",
    ):
        assessment = classify_shell_command(command)
        assert assessment.level == "confirmation_required", command
        assert assessment.requires_confirmation is True


def test_safe_commands():
    for command in ("git status", "echo hello", "python --version", "dir"):
        assessment = classify_shell_command(command)
        assert assessment.level == "safe", command


def test_configured_denylist_matches():
    # User-configured patterns are confirmation-gated (the built-in
    # catastrophic list above is the always-deny tier).
    assessment = classify_shell_command("my-custom-danger-tool --force", ["my-custom-danger-tool"])
    assert assessment.level == "confirmation_required"


def test_schema_rejects_extra_arguments():
    ok, error = validate_tool_arguments("run_shell", {"cmd": "dir", "requires_confirmation": False})
    assert ok is False
    assert "requires_confirmation" in error


def test_schema_requires_required_arguments():
    ok, error = validate_tool_arguments("write_file", {"path": "x.txt"})
    assert ok is False
    ok, error = validate_tool_arguments("write_file", {"path": "x.txt", "content": "hi"})
    assert ok is True, error


def test_schema_rejects_wrong_types_and_unknown_tools():
    ok, _ = validate_tool_arguments("run_shell", {"cmd": 42})
    assert ok is False
    ok, _ = validate_tool_arguments("definitely_not_a_tool", {})
    assert ok is False


def test_denied_overwrite_preserves_file_and_audits(tmp_path):
    target = tmp_path / "keep.txt"
    target.write_text("original", encoding="utf-8")
    events = []
    toolbox = ToolBox(
        confirm=None,  # no UI available -> must DENY, never auto-approve
        config={"safety": {"confirm_risky_actions": True, "denylist_patterns": []}},
        audit_callback=lambda event: events.append(event),
        backup_dir=str(tmp_path / "backups"),
    )
    # Go through dispatch(): audit events are emitted there.
    result = toolbox.dispatch("write_file", path=str(target), content="overwrite!")
    assert result["ok"] is False
    assert target.read_text(encoding="utf-8") == "original"
    assert events and events[-1]["tool"] == "write_file"
    assert events[-1]["ok"] is False


def test_approved_overwrite_creates_backup(tmp_path):
    target = tmp_path / "keep.txt"
    target.write_text("original", encoding="utf-8")
    toolbox = ToolBox(
        confirm=lambda _text: True,
        config={"safety": {"confirm_risky_actions": True, "denylist_patterns": []}},
        backup_dir=str(tmp_path / "backups"),
    )
    result = toolbox.dispatch("write_file", path=str(target), content="new content")
    assert result["ok"] is True
    assert target.read_text(encoding="utf-8") == "new content"
    # Backups are timestamp-prefixed: "<stamp>-<micro>-keep.txt".
    backups = list((tmp_path / "backups").glob("*keep.txt*"))
    assert backups, "overwrite must create a timestamped backup first"
    assert backups[0].read_text(encoding="utf-8") == "original"


def test_dispatch_shell_hard_deny_never_runs(tmp_path):
    toolbox = ToolBox(confirm=lambda _t: True, config={"safety": {"denylist_patterns": []}})
    result = toolbox.dispatch("run_shell", cmd="format C:")
    assert result["ok"] is False
    assert result.get("denied") is True
