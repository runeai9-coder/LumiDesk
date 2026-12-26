"""AppData storage: config bootstrap, SQLite CRUD, GGUF import planning."""

from __future__ import annotations

from core.storage import (
    Storage,
    StoragePaths,
    atomic_write_json,
    ensure_user_config,
    import_model_files,
    load_json_file,
)


def _paths(tmp_path):
    return StoragePaths.from_config(None, tmp_path).ensure()


def test_first_run_copies_factory_config(tmp_path):
    paths = _paths(tmp_path)
    loaded = ensure_user_config(paths)
    assert loaded.created is True
    assert loaded.config["schema_version"] == 2
    assert paths.config_path.exists()
    stored, error = load_json_file(paths.config_path)
    assert error is None
    assert stored["inference"]["n_ctx"] == 4096


def test_existing_user_config_is_preserved_and_merged(tmp_path):
    paths = _paths(tmp_path)
    first = ensure_user_config(paths)
    first.config["inference"]["temperature"] = 0.42
    atomic_write_json(paths.config_path, first.config)
    again = ensure_user_config(paths)
    assert again.created is False
    assert again.config["inference"]["temperature"] == 0.42
    # Factory keys still present after merge.
    assert again.config["safety"]["never_auto_approve"] is True


def test_session_note_and_audit_roundtrip(tmp_path):
    storage = Storage(_paths(tmp_path))
    session_id = storage.create_session(title="hello session")
    storage.add_message(session_id, "user", "first message")
    storage.add_message(session_id, "assistant", "second message")
    storage.update_session(session_id, status="complete", steps=3)

    session = storage.get_session(session_id, include_messages=True)
    assert session["status"] == "complete"
    assert [m["role"] for m in session["messages"]] == ["user", "assistant"]
    assert storage.list_sessions()[0]["message_count"] == 2

    note = storage.create_note("remember the milk", color="leaf", pinned=True)
    assert storage.get_note(note["id"])["text"] == "remember the milk"
    storage.update_note(note["id"], text="remember the eggs")
    assert storage.list_notes()[0]["text"] == "remember the eggs"
    assert storage.delete_note(note["id"]) is True

    storage.record_audit(
        {
            "tool": "run_shell",
            "arguments": {"command": "git status"},
            "ok": True,
            "confirmation_status": "not_required",
            "duration_sec": 0.25,
            "result_preview": "clean",
        }
    )
    rows = storage.list_audit()
    assert rows[0]["tool"] == "run_shell"
    assert rows[0]["ok"] is True
    assert rows[0]["arguments"] == {"command": "git status"}
    storage.close()


def test_import_copies_valid_and_skips_duplicates_and_invalid(tmp_path, fake_gguf):
    paths = _paths(tmp_path)
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    source_dir = tmp_path / "downloads"
    source_dir.mkdir()

    good = fake_gguf("Qwen2.5-7B-Instruct-Q4_K_M.gguf", size=8192)
    # Move the "download" into the downloads folder to simulate an import.
    import shutil

    download = source_dir / good.name
    shutil.copyfile(good, download)
    duplicate = source_dir / "Qwen2.5-7B-Instruct-Q4_K_M (1).gguf"
    shutil.copyfile(good, duplicate)
    invalid = source_dir / "broken.gguf"
    invalid.write_bytes(b"NOPE" + b"\x00" * 8192)

    results = import_model_files(
        [str(download), str(duplicate), str(invalid)],
        str(models_dir),
        minimum_bytes=1024,
    )
    by_name = {r["name"]: r for r in results}
    assert (models_dir / "Qwen2.5-7B-Instruct-Q4_K_M.gguf").exists()
    assert by_name[download.name]["action"] == "copy"
    # The (1) duplicate of the same import must be skipped, not copied as a second 4GB file.
    assert by_name[duplicate.name]["action"] == "skip"
    assert by_name[invalid.name]["action"] == "skip"
    assert "GGUF" in by_name[invalid.name]["reason"] or "magic" in by_name[invalid.name]["reason"].lower()
    storage_paths = paths
    assert storage_paths is not None
