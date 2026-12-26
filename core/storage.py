"""
core/storage.py
===============
Mutable-state storage for Water Flow.

Layout (created under ``%APPDATA%/WaterFlow`` on Windows)::

    config.json              user configuration (repo config.json is defaults)
    waterflow.sqlite3        sessions, messages, notes, audit log
    logs/waterflow.log       rotating application log
    backups/                 pre-overwrite file backups + recovered configs
    notes/                   legacy/file note artifacts
    screenshots/             local observation artifacts

The module is Qt-free and import-safe on any platform.  All JSON writes are
atomic (temporary sibling + fsync + ``os.replace``).
"""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from .model_host import DEFAULT_MIN_GGUF_BYTES, validate_gguf_file
except ImportError:  # pragma: no cover - direct execution fallback
    from model_host import DEFAULT_MIN_GGUF_BYTES, validate_gguf_file  # type: ignore


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
def get_app_data_dir(app_name: str = "WaterFlow") -> Path:
    """Return the per-user mutable data directory."""

    override = os.environ.get("WATERFLOW_APPDATA")
    if override:
        return Path(override)
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / app_name
        return Path.home() / "AppData" / "Roaming" / app_name
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / app_name
    return Path.home() / ".local" / "share" / app_name


def _safe_child_name(value: Any, fallback: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    text = Path(text).name
    return text or fallback


@dataclass(frozen=True)
class StoragePaths:
    root: Path
    config_path: Path
    database_path: Path
    logs_dir: Path
    backups_dir: Path
    notes_dir: Path
    screenshots_dir: Path
    crash_dir: Path

    @classmethod
    def from_config(
        cls,
        config: Optional[dict] = None,
        app_data_dir: Optional[str | Path] = None,
    ) -> "StoragePaths":
        root = Path(app_data_dir) if app_data_dir else get_app_data_dir()
        storage_cfg = ((config or {}).get("storage", {}) or {})
        return cls(
            root=root,
            config_path=root / _safe_child_name(storage_cfg.get("config_name"), "config.json"),
            database_path=root
            / _safe_child_name(storage_cfg.get("database_name"), "waterflow.sqlite3"),
            logs_dir=root / _safe_child_name(storage_cfg.get("logs_dir_name"), "logs"),
            backups_dir=root
            / _safe_child_name(storage_cfg.get("backups_dir_name"), "backups"),
            notes_dir=root / "notes",
            screenshots_dir=root / "screenshots",
            crash_dir=root / "crash_reports",
        )

    def ensure(self) -> "StoragePaths":
        for directory in (
            self.root,
            self.logs_dir,
            self.backups_dir,
            self.notes_dir,
            self.screenshots_dir,
            self.crash_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        return self

    @property
    def log_path(self) -> Path:
        return self.logs_dir / "waterflow.log"


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def repo_defaults_path() -> Path:
    return repo_root() / "config.json"


# --------------------------------------------------------------------------- #
# JSON / config helpers
# --------------------------------------------------------------------------- #
def deep_merge(base: Any, override: Any) -> Any:
    if not isinstance(base, dict) or not isinstance(override, dict):
        return copy.deepcopy(override)
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def atomic_write_json(path: str | Path, data: Any) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.parent / f".{destination.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass
    return destination


def atomic_write_text(path: str | Path, text: str) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.parent / f".{destination.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(str(text))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass
    return destination


def load_json_file(path: str | Path) -> Tuple[Any, Optional[str]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle), None
    except FileNotFoundError:
        return None, f"Config file not found: {path}"
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"Could not read {path}: {exc}"


def validate_config(config: dict) -> List[str]:
    """Lightweight semantic validation (the JSON schema is the contract)."""

    errors: List[str] = []
    if not isinstance(config, dict):
        return ["Config root must be a JSON object."]
    if int(config.get("schema_version", 0) or 0) != 2:
        errors.append("schema_version must be 2.")
    inference = config.get("inference", {}) or {}
    try:
        n_ctx = int(inference.get("n_ctx", 4096))
        n_ctx_max = int(inference.get("n_ctx_max", 8192))
        if not (512 <= n_ctx <= n_ctx_max <= 8192):
            errors.append("inference.n_ctx/n_ctx_max are outside the supported range.")
    except (TypeError, ValueError):
        errors.append("inference.n_ctx must be an integer.")
    fallbacks = inference.get("fallback_gpu_layers", [])
    if not isinstance(fallbacks, list) or any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in fallbacks
    ):
        errors.append("inference.fallback_gpu_layers must be a list of non-negative integers.")
    agent = config.get("agent", {}) or {}
    try:
        if not (1 <= int(agent.get("max_steps", 15)) <= 15):
            errors.append("agent.max_steps must be between 1 and 15.")
    except (TypeError, ValueError):
        errors.append("agent.max_steps must be an integer.")
    slots = config.get("slots", {}) or {}
    for slot in ("orchestrator", "coder", "backup"):
        if slot not in slots:
            errors.append(f"slots.{slot} is missing.")
    return errors


@dataclass
class LoadedConfig:
    config: Dict[str, Any]
    path: Path
    warnings: List[str] = field(default_factory=list)
    created: bool = False
    recovered_backup: Optional[Path] = None


def _load_repo_defaults(explicit: Optional[str | Path]) -> dict:
    path = Path(explicit) if explicit else repo_defaults_path()
    data, error = load_json_file(path)
    if error or not isinstance(data, dict):
        return {}
    return data


def ensure_user_config(
    paths: Optional[StoragePaths] = None,
    defaults: Optional[dict] = None,
    repo_defaults: Optional[str | Path] = None,
) -> LoadedConfig:
    """Create/merge/repair the AppData user config and return it.

    * First run: factory defaults are copied atomically to AppData.
    * Existing user config: deeply merged over factory defaults so new
      settings appear without losing user choices.
    * Corrupt user config: copied to ``backups/`` and replaced with merged
      defaults; the recovery path is reported in warnings.
    """

    paths = (paths or StoragePaths.from_config()).ensure()
    factory = deep_merge(_load_repo_defaults(repo_defaults), defaults or {})
    warnings: List[str] = []

    if not paths.config_path.exists():
        config = copy.deepcopy(factory)
        atomic_write_json(paths.config_path, config)
        return LoadedConfig(config=config, path=paths.config_path, created=True)

    raw, error = load_json_file(paths.config_path)
    if error or not isinstance(raw, dict):
        recovered: Optional[Path] = None
        try:
            recovered = backup_file(paths.config_path, paths.backups_dir)
            warnings.append(
                f"User config was unreadable ({error}); recovered backup: {recovered}."
            )
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"User config was unreadable ({error}); backup failed: {exc}.")
        config = copy.deepcopy(factory)
        atomic_write_json(paths.config_path, config)
        return LoadedConfig(
            config=config,
            path=paths.config_path,
            warnings=warnings,
            created=False,
            recovered_backup=recovered,
        )

    config = deep_merge(factory, raw)
    for validation_error in validate_config(config):
        warnings.append(f"Config validation: {validation_error}; safe value applied where possible.")
        # Clamp the two safety-critical numeric fields even if a hand-edited
        # user config is out of range.
        inference = config.setdefault("inference", {})
        try:
            inference["n_ctx"] = max(512, min(8192, int(inference.get("n_ctx", 4096))))
            inference["n_ctx_max"] = 8192
        except Exception:
            inference["n_ctx"] = 4096
            inference["n_ctx_max"] = 8192
        agent = config.setdefault("agent", {})
        try:
            agent["max_steps"] = max(1, min(15, int(agent.get("max_steps", 15))))
        except Exception:
            agent["max_steps"] = 15
    atomic_write_json(paths.config_path, config)
    return LoadedConfig(config=config, path=paths.config_path, warnings=warnings)


def save_user_config(paths: StoragePaths, config: dict) -> Path:
    paths.ensure()
    return atomic_write_json(paths.config_path, config)


# --------------------------------------------------------------------------- #
# File copy / backup / GGUF import
# --------------------------------------------------------------------------- #
def _timestamp_us() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y%m%d-%H%M%S-") + f"{now.microsecond:06d}"


def backup_file(source: str | Path, backups_dir: Optional[str | Path] = None) -> Path:
    """Copy ``source`` into the backups directory with a unique timestamp."""

    source_path = Path(source)
    if not source_path.is_file():
        raise FileNotFoundError(f"Cannot back up missing file: {source_path}")
    directory = Path(backups_dir) if backups_dir else StoragePaths.from_config().backups_dir
    directory.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", source_path.name) or "file"
    destination = directory / f"{_timestamp_us()}-{safe_name}"
    copy_file_atomically(source_path, destination)
    return destination


def copy_file_atomically(
    source: str | Path,
    destination: str | Path,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    chunk_size: int = 1024 * 1024,
) -> Path:
    """Copy a file via a temporary sibling and atomic replace."""

    source_path = Path(source)
    destination_path = Path(destination)
    if not source_path.is_file():
        raise FileNotFoundError(f"Source file not found: {source_path}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    total = source_path.stat().st_size
    temporary = destination_path.parent / (
        f".{destination_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    copied = 0
    try:
        with open(source_path, "rb") as source_handle, open(temporary, "wb") as dest_handle:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("File copy cancelled.")
                chunk = source_handle.read(max(8192, int(chunk_size)))
                if not chunk:
                    break
                dest_handle.write(chunk)
                copied += len(chunk)
                if progress_callback:
                    progress_callback(
                        {
                            "phase": "copying",
                            "source": str(source_path),
                            "destination": str(destination_path),
                            "copied_bytes": copied,
                            "total_bytes": total,
                            "percent": int((copied / total) * 100) if total else 100,
                        }
                    )
            dest_handle.flush()
            os.fsync(dest_handle.fileno())
        os.replace(temporary, destination_path)
        return destination_path
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


def free_space_bytes(path: str | Path) -> int:
    target = Path(path)
    directory = target if target.is_dir() else target.parent
    directory.mkdir(parents=True, exist_ok=True)
    return int(shutil_disk_usage(directory))


def shutil_disk_usage(path: Path) -> int:  # indirection for clarity/testing
    import shutil

    return shutil.disk_usage(path).free


_DUPLICATE_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")


def normalized_model_base(filename: str) -> str:
    stem = Path(filename).stem
    return _DUPLICATE_SUFFIX_RE.sub("", stem).lower()


def plan_model_import(
    source_paths: Sequence[str],
    model_dir: str | Path,
    minimum_bytes: int = DEFAULT_MIN_GGUF_BYTES,
) -> List[Dict[str, Any]]:
    """Validate and de-duplicate ``source_paths`` before any copy starts."""

    destination_dir = Path(model_dir)
    existing_names = set()
    existing_bases = set()
    if destination_dir.is_dir():
        for entry in destination_dir.iterdir():
            if entry.is_file() and entry.suffix.lower() == ".gguf":
                existing_names.add(entry.name.lower())
                existing_bases.add(normalized_model_base(entry.name))

    plan: List[Dict[str, Any]] = []
    planned_names: set[str] = set()
    planned_bases: set[str] = set()
    models_root = destination_dir.resolve() if destination_dir.exists() else destination_dir.absolute()

    for raw_source in source_paths:
        source = Path(os.path.expandvars(os.path.expanduser(str(raw_source))))
        item: Dict[str, Any] = {
            "source": str(source),
            "name": source.name,
            "destination": str(destination_dir / source.name),
            "action": "skip",
            "reason": "",
            "size": 0,
        }
        if not source.is_file():
            item["reason"] = "Source file not found."
            plan.append(item)
            continue
        item["size"] = source.stat().st_size
        try:
            source_resolved = source.resolve()
        except OSError:
            source_resolved = source.absolute()
        destination = (models_root / source.name)
        if destination == source_resolved or str(destination).lower() == str(source_resolved).lower():
            item["reason"] = "File is already in the models folder."
            plan.append(item)
            continue
        valid, error = validate_gguf_file(str(source), int(minimum_bytes))
        if not valid:
            item["reason"] = error
            plan.append(item)
            continue
        base = normalized_model_base(source.name)
        if source.name.lower() in existing_names or base in existing_bases:
            item["reason"] = "Duplicate model; the existing copy was kept."
            plan.append(item)
            continue
        if source.name.lower() in planned_names or base in planned_bases:
            item["reason"] = "Duplicate within this import; only the first copy was kept."
            plan.append(item)
            continue
        item["action"] = "copy"
        item["reason"] = "Ready to copy."
        planned_names.add(source.name.lower())
        planned_bases.add(base)
        plan.append(item)
    return plan


def import_model_files(
    source_paths: Sequence[str],
    model_dir: str | Path,
    *,
    minimum_bytes: int = DEFAULT_MIN_GGUF_BYTES,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> List[Dict[str, Any]]:
    """Validate, space-check, then atomically copy GGUF files.

    Runs synchronously; call it from a worker thread (the overlay does).
    Returns one result dict per source path.
    """

    destination_dir = Path(model_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    plan = plan_model_import(source_paths, destination_dir, minimum_bytes)
    copy_items = [item for item in plan if item["action"] == "copy"]
    required = sum(int(item["size"]) for item in copy_items)
    if required:
        free = free_space_bytes(destination_dir)
        if free < required:
            message = (
                f"Not enough free disk space to import models: {required} bytes required, "
                f"{free} bytes available."
            )
            if progress_callback:
                progress_callback({"phase": "error", "message": message})
            for item in copy_items:
                item["action"] = "skip"
                item["reason"] = message
            return plan

    results: List[Dict[str, Any]] = []
    total_files = max(1, len(copy_items))
    copied_files = 0
    for item in plan:
        result = dict(item)
        result["ok"] = item["action"] == "copy"
        if item["action"] != "copy":
            results.append(result)
            continue
        if cancel_event is not None and cancel_event.is_set():
            result.update(ok=False, action="skip", reason="Import cancelled.")
            results.append(result)
            continue

        def _progress(payload: Dict[str, Any], _item=item) -> None:
            if progress_callback:
                enriched = dict(payload)
                enriched.update(
                    {
                        "name": _item["name"],
                        "file_index": copied_files + 1,
                        "file_count": total_files,
                    }
                )
                progress_callback(enriched)

        try:
            copy_file_atomically(
                item["source"],
                item["destination"],
                progress_callback=_progress,
                cancel_event=cancel_event,
            )
            copied_files += 1
            result["ok"] = True
            result["reason"] = "Copied."
            if progress_callback:
                progress_callback(
                    {
                        "phase": "file_done",
                        "name": item["name"],
                        "destination": item["destination"],
                        "file_index": copied_files,
                        "file_count": total_files,
                        "percent": int((copied_files / total_files) * 100),
                        "message": f"Copied {item['name']}",
                    }
                )
        except InterruptedError:
            result.update(ok=False, action="skip", reason="Import cancelled.")
        except Exception as exc:  # noqa: BLE001
            result.update(ok=False, reason=f"Copy failed: {exc}")
            if progress_callback:
                progress_callback({"phase": "error", "name": item["name"], "message": str(exc)})
        results.append(result)
    return results


def list_backups(backups_dir: Optional[str | Path] = None, limit: int = 200) -> List[Dict[str, Any]]:
    directory = Path(backups_dir) if backups_dir else StoragePaths.from_config().backups_dir
    if not directory.is_dir():
        return []
    files = [path for path in directory.iterdir() if path.is_file()]
    files.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return [
        {
            "path": str(path),
            "name": path.name,
            "size": path.stat().st_size,
            "modified_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
        }
        for path in files[: max(0, int(limit))]
    ]


def restore_backup(backup_path: str | Path, destination: str | Path, backups_dir=None) -> Path:
    """Restore a backup, first backing up the current destination if present."""

    source = Path(backup_path)
    target = Path(destination)
    if not source.is_file():
        raise FileNotFoundError(f"Backup not found: {source}")
    if target.is_file():
        backup_file(target, backups_dir)
    return copy_file_atomically(source, target)


# --------------------------------------------------------------------------- #
# SQLite storage
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    model_slot TEXT,
    steps INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    tool_name TEXT,
    content TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS notes (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT 'amber',
    pinned INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_pinned ON notes(pinned DESC, updated_at DESC);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    tool TEXT NOT NULL,
    arguments TEXT NOT NULL DEFAULT '{}',
    ok INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    confirmation_status TEXT NOT NULL DEFAULT 'not_required',
    duration_sec REAL NOT NULL DEFAULT 0,
    result_preview TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_tool ON audit_log(tool, id DESC);
"""


class Storage:
    """Thread-safe SQLite store for sessions, messages, notes, and audit."""

    def __init__(
        self,
        paths: Optional[StoragePaths] = None,
        config: Optional[dict] = None,
        app_data_dir: Optional[str | Path] = None,
        database_path: Optional[str | Path] = None,
    ) -> None:
        self.paths = (paths or StoragePaths.from_config(config, app_data_dir)).ensure()
        if database_path:
            self.paths = StoragePaths(
                root=self.paths.root,
                config_path=self.paths.config_path,
                database_path=Path(database_path),
                logs_dir=self.paths.logs_dir,
                backups_dir=self.paths.backups_dir,
                notes_dir=self.paths.notes_dir,
                screenshots_dir=self.paths.screenshots_dir,
                crash_dir=self.paths.crash_dir,
            )
        self.paths.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.paths.database_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- sessions/messages ------------------------------------------------ #
    def create_session(
        self,
        title: str = "",
        model_slot: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> str:
        session_id = uuid.uuid4().hex
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions(id,title,status,model_slot,steps,started_at,updated_at,metadata) "
                "VALUES(?,?,?,?,0,?,?,?)",
                (
                    session_id,
                    str(title or ""),
                    "running",
                    model_slot,
                    now,
                    now,
                    json.dumps(metadata or {}, ensure_ascii=False),
                ),
            )
            self._conn.commit()
        return session_id

    def update_session(
        self,
        session_id: str,
        *,
        title: Optional[str] = None,
        status: Optional[str] = None,
        model_slot: Optional[str] = None,
        steps: Optional[int] = None,
        metadata: Optional[dict] = None,
    ) -> None:
        updates: List[str] = ["updated_at=?"]
        values: List[Any] = [_now_iso()]
        if title is not None:
            updates.append("title=?")
            values.append(str(title))
        if status is not None:
            updates.append("status=?")
            values.append(str(status))
        if model_slot is not None:
            updates.append("model_slot=?")
            values.append(str(model_slot))
        if steps is not None:
            updates.append("steps=?")
            values.append(int(steps))
        if metadata is not None:
            updates.append("metadata=?")
            values.append(json.dumps(metadata, ensure_ascii=False))
        values.append(str(session_id))
        with self._lock:
            self._conn.execute(f"UPDATE sessions SET {', '.join(updates)} WHERE id=?", values)
            self._conn.commit()

    @staticmethod
    def _session_row(row: sqlite3.Row, message_count: int = 0, preview: str = "") -> dict:
        data = dict(row)
        try:
            data["metadata"] = json.loads(data.get("metadata") or "{}")
        except json.JSONDecodeError:
            data["metadata"] = {}
        data["message_count"] = int(message_count or 0)
        data["preview"] = preview or ""
        return data

    def get_session(self, session_id: str, include_messages: bool = False) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                return None
            count_row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE session_id=?", (session_id,)
            ).fetchone()
            session = self._session_row(row, int(count_row["c"]))
            if include_messages:
                session["messages"] = self.list_messages(session_id)
            return session

    def list_sessions(self, limit: int = 100) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.*, COUNT(m.id) AS message_count,
                       COALESCE((SELECT substr(m2.content,1,240) FROM messages m2
                                 WHERE m2.session_id=s.id ORDER BY m2.id DESC LIMIT 1),'') AS preview
                FROM sessions s LEFT JOIN messages m ON m.session_id=s.id
                GROUP BY s.id
                ORDER BY s.updated_at DESC, s.started_at DESC
                LIMIT ?
                """,
                (max(0, int(limit)),),
            ).fetchall()
            return [self._session_row(row, row["message_count"], row["preview"]) for row in rows]

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        tool_name: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> int:
        now = _now_iso()
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO messages(session_id,role,tool_name,content,metadata,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (
                    str(session_id),
                    str(role),
                    str(tool_name) if tool_name else None,
                    str(content),
                    json.dumps(metadata or {}, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at=? WHERE id=?", (now, str(session_id))
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def list_messages(self, session_id: str, limit: int = 500) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE session_id=? ORDER BY id ASC LIMIT ?",
                (str(session_id), max(0, int(limit))),
            ).fetchall()
            result = []
            for row in rows:
                data = dict(row)
                try:
                    data["metadata"] = json.loads(data.get("metadata") or "{}")
                except json.JSONDecodeError:
                    data["metadata"] = {}
                result.append(data)
            return result

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM sessions WHERE id=?", (str(session_id),))
            self._conn.commit()
            return cursor.rowcount > 0

    def clear_history(self) -> int:
        with self._lock:
            count = int(self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            self._conn.execute("DELETE FROM sessions")
            self._conn.commit()
            return count

    # -- notes ------------------------------------------------------------ #
    @staticmethod
    def _note_row(row: sqlite3.Row) -> dict:
        data = dict(row)
        data["pinned"] = bool(data.get("pinned"))
        return data

    def create_note(
        self,
        text: str,
        color: str = "amber",
        pinned: bool = False,
        note_id: Optional[str] = None,
    ) -> dict:
        value = str(text or "").strip()
        if not value:
            raise ValueError("Note text must not be empty.")
        now = _now_iso()
        data = {
            "id": str(note_id or uuid.uuid4().hex),
            "text": value,
            "color": str(color or "amber"),
            "pinned": bool(pinned),
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._conn.execute(
                "INSERT INTO notes(id,text,color,pinned,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (data["id"], data["text"], data["color"], int(data["pinned"]), now, now),
            )
            self._conn.commit()
        return data

    def list_notes(self) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notes ORDER BY pinned DESC, updated_at DESC"
            ).fetchall()
            return [self._note_row(row) for row in rows]

    def get_note(self, note_id: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM notes WHERE id=?", (str(note_id),)).fetchone()
            return self._note_row(row) if row else None

    def update_note(
        self,
        note_id: str,
        *,
        text: Optional[str] = None,
        color: Optional[str] = None,
        pinned: Optional[bool] = None,
    ) -> Optional[dict]:
        updates: List[str] = ["updated_at=?"]
        values: List[Any] = [_now_iso()]
        if text is not None:
            if not str(text).strip():
                raise ValueError("Note text must not be empty.")
            updates.append("text=?")
            values.append(str(text))
        if color is not None:
            updates.append("color=?")
            values.append(str(color))
        if pinned is not None:
            updates.append("pinned=?")
            values.append(int(bool(pinned)))
        values.append(str(note_id))
        with self._lock:
            self._conn.execute(f"UPDATE notes SET {', '.join(updates)} WHERE id=?", values)
            self._conn.commit()
        return self.get_note(note_id)

    def delete_note(self, note_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM notes WHERE id=?", (str(note_id),))
            self._conn.commit()
            return cursor.rowcount > 0

    # -- audit ------------------------------------------------------------ #
    def record_audit(self, event: dict) -> int:
        event = dict(event or {})
        timestamp = str(event.get("timestamp") or _now_iso())
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO audit_log(timestamp,tool,arguments,ok,error,confirmation_status,duration_sec,result_preview) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    timestamp,
                    str(event.get("tool", "")),
                    json.dumps(event.get("arguments", {}), ensure_ascii=False, default=str),
                    1 if event.get("ok") else 0,
                    str(event["error"]) if event.get("error") else None,
                    str(event.get("confirmation_status", "not_required")),
                    float(event.get("duration_sec", 0) or 0),
                    str(event.get("result_preview", "")),
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def list_audit(
        self,
        limit: int = 200,
        tool: Optional[str] = None,
        ok: Optional[bool] = None,
    ) -> List[dict]:
        clauses: List[str] = []
        values: List[Any] = []
        if tool:
            clauses.append("tool=?")
            values.append(str(tool))
        if ok is not None:
            clauses.append("ok=?")
            values.append(1 if ok else 0)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(max(0, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ?", values
            ).fetchall()
            result = []
            for row in rows:
                data = dict(row)
                data["ok"] = bool(data["ok"])
                try:
                    data["arguments"] = json.loads(data.get("arguments") or "{}")
                except json.JSONDecodeError:
                    data["arguments"] = {}
                result.append(data)
            return result

    def clear_audit(self) -> int:
        with self._lock:
            count = int(self._conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])
            self._conn.execute("DELETE FROM audit_log")
            self._conn.commit()
            return count

    # -- backups ---------------------------------------------------------- #
    def backup_file(self, source: str | Path) -> Path:
        return backup_file(source, self.paths.backups_dir)

    def list_backups(self, limit: int = 200) -> List[dict]:
        return list_backups(self.paths.backups_dir, limit)

    def restore_backup(self, backup_path: str | Path, destination: str | Path) -> Path:
        return restore_backup(backup_path, destination, self.paths.backups_dir)


# --------------------------------------------------------------------------- #
# Logging and crash reports
# --------------------------------------------------------------------------- #
def configure_logging(
    paths: Optional[StoragePaths] = None,
    level: str = "INFO",
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
):
    """Configure the root ``waterflow`` logger with a rotating file handler."""

    import logging
    from logging.handlers import RotatingFileHandler

    paths = (paths or StoragePaths.from_config()).ensure()
    logger = logging.getLogger("waterflow")
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    logger.propagate = False
    marker = "_waterflow_rotating_handler"
    if any(getattr(handler, marker, False) for handler in logger.handlers):
        return logger
    handler = RotatingFileHandler(
        str(paths.log_path),
        maxBytes=max(1024, int(max_bytes)),
        backupCount=max(0, int(backup_count)),
        encoding="utf-8",
    )
    setattr(handler, marker, True)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    logger.addHandler(handler)
    return logger


def write_crash_report(
    exc_info=None,
    paths: Optional[StoragePaths] = None,
    context: str = "",
) -> Path:
    paths = (paths or StoragePaths.from_config()).ensure()
    stamp = _timestamp_us()
    destination = paths.crash_dir / f"crash-{stamp}.txt"
    if exc_info is None:
        exc_info = sys.exc_info()
    traceback_text = "".join(traceback.format_exception(*exc_info)) if exc_info[0] else "(no exception)"
    content = (
        "Water Flow crash report\n"
        f"Created: {datetime.now(timezone.utc).isoformat()}\n"
        f"Context: {context}\n"
        f"Platform: {sys.platform}\n"
        f"Python: {sys.version}\n\n"
        f"{traceback_text}"
    )
    atomic_write_text(destination, content)
    return destination


def install_crash_hook(paths: Optional[StoragePaths] = None):
    """Install a sys.excepthook that writes a crash report, then chains."""

    previous = sys.excepthook

    def hook(exc_type, exc, tb) -> None:
        try:
            write_crash_report((exc_type, exc, tb), paths)
        except Exception:
            pass
        if previous is not None:
            previous(exc_type, exc, tb)

    sys.excepthook = hook
    return hook


def open_path(path: str | Path) -> bool:
    """Open a folder/file with the OS handler.  Used by Settings/Models."""

    target = Path(path)
    if not target.exists():
        return False
    try:
        if os.name == "nt":
            os.startfile(target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            os.system(f"open {str(target)!r}")  # noqa: S605 - local path string
        else:
            os.system(f"xdg-open {str(target)!r}")  # noqa: S605
        return True
    except Exception:
        return False
