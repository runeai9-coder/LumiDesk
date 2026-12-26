"""ModelManager scanning: role detection, duplicates, manual assignments."""

from __future__ import annotations

import pytest

from core.model_manager import ModelManager, detect_role


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("Qwen2.5-7B-Instruct-Q4_K_M.gguf", "orchestrator"),
        ("Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf", "coder"),
        ("Phi-3.5-mini-instruct-Q4_K_M.gguf", "backup"),
        ("models/qwen2.5-coder-7b-q4_k_m.gguf", "coder"),
        ("llava-v1.6-mistral-7b.Q4_K_M.gguf", None),
        ("some-random-model (1).gguf", None),
    ],
)
def test_detect_role(filename, expected):
    assert detect_role(filename) == expected


def _manager(tmp_path, config):
    merged = dict(config)
    merged["model_dir"] = str(tmp_path / "models")
    merged.setdefault("models", {})
    merged["models"] = {**merged["models"], "minimum_gguf_bytes": 1024}
    manager = ModelManager(config_path=None, config=merged)
    return manager


def test_scan_resolves_slots_and_reports_problems(tmp_path, fake_gguf, repo_config):
    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True)
    fake_gguf("models/Qwen2.5-7B-Instruct-Q4_K_M.gguf", size=8192)
    fake_gguf("models/Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf", size=8192)
    fake_gguf("models/Phi-3.5-mini-instruct-Q4_K_M.gguf", size=8192)
    fake_gguf("models/Qwen2.5-7B-Instruct-Q4_K_M (1).gguf", size=8192)
    (models_dir / "tiny.gguf").write_bytes(b"GGUF")  # below minimum size
    (models_dir / "notes.txt").write_text("not a model", encoding="utf-8")

    manager = _manager(tmp_path, repo_config)
    status = manager.scan()

    assert status["slot_paths"]["orchestrator"].endswith("Qwen2.5-7B-Instruct-Q4_K_M.gguf")
    assert status["slot_paths"]["coder"].endswith("Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf")
    assert status["slot_paths"]["backup"].endswith("Phi-3.5-mini-instruct-Q4_K_M.gguf")
    assert status["has_orchestrator"] and status["has_coder"] and status["has_backup"]
    assert status["duplicates"], "the (1) copy must be reported as a duplicate"
    invalid_names = {item["name"] for item in status["invalid_files"]}
    assert "tiny.gguf" in invalid_names
    # Non-GGUF files are invisible to the loader entirely.
    assert all("notes.txt" != item["name"] for item in status["discovered"])


def test_manual_assignment_survives_rescan_when_file_missing(tmp_path, fake_gguf, repo_config):
    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True)
    backup_file = fake_gguf("models/Phi-3.5-mini-instruct-Q4_K_M.gguf", size=8192)

    manager = _manager(tmp_path, repo_config)
    manager.scan()
    assert manager.assign_slot("backup", backup_file.name) is True
    assert manager.config["slots"]["backup"]["path"]

    backup_file.unlink()
    status = manager.scan()
    # Resolved slot is empty (file gone) but the stored assignment is preserved.
    assert status["slot_paths"]["backup"] == ""
    assert manager.config["slots"]["backup"]["path"]


def test_vision_slot_disabled_by_default(tmp_path, repo_config):
    manager = _manager(tmp_path, repo_config)
    assert manager.slot_enabled("vision") is False
    assert manager.set_slot_enabled("vision", True) is True
    assert manager.slot_enabled("vision") is True
