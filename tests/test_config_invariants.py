"""Factory config invariants the v0.2 safety/UX guarantees rely on."""

from __future__ import annotations

from core.storage import validate_config
from version import __version__


def test_schema_and_version(repo_config):
    assert repo_config["schema_version"] == 2
    assert repo_config["app"]["version"] == __version__ == "0.2.0"
    assert validate_config(repo_config) == []


def test_inference_defaults_fit_6gb_card(repo_config):
    inference = repo_config["inference"]
    assert inference["n_ctx"] == 4096
    assert inference["n_ctx_max"] == 8192
    assert inference["n_ctx"] <= inference["n_ctx_max"]
    # OOM fallback releases all the way to CPU layers.
    assert inference["fallback_gpu_layers"] == [32, 24, 16, 0]
    assert inference["flash_attn"] is True


def test_agent_and_safety_bounds(repo_config):
    assert repo_config["agent"]["max_steps"] == 15
    assert repo_config["safety"]["never_auto_approve"] is True
    assert repo_config["safety"]["confirm_risky_actions"] is True
    assert repo_config["agent"]["parse_repair_attempts"] == 1


def test_hotkey_and_vision_defaults(repo_config):
    assert repo_config["hotkey"]["toggle_command"] == "ctrl+alt+space"
    assert repo_config["hotkey"]["command_palette"] == "ctrl+k"
    assert repo_config["slots"]["vision"]["enabled"] is False
    assert repo_config["observer"]["ocr_enabled"] is False


def test_all_three_text_slots_declared(repo_config):
    for slot in ("orchestrator", "coder", "backup", "vision"):
        assert slot in repo_config["slots"]
