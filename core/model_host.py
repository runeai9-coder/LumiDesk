"""
core/model_host.py
===================
Spawned worker process that owns exactly one llama.cpp model.

The parent process (``core.model_manager.ModelManager``) talks to this module
over a duplex multiprocessing Pipe.  Keeping llama.cpp in a child process is
deliberate: killing the child is the only reliable way to guarantee that all
native CUDA/VRAM allocations from a 7B model are released before another 7B
model is loaded on a 6 GB RTX 3050.

Protocol (plain dicts):

    Parent -> host
      {"type": "load",     "id": n, "path": str, "settings": {...}}
      {"type": "generate", "id": n, "messages": [...], "params": {...}}
      {"type": "test",     "id": n}
      {"type": "ping",     "id": n}
      {"type": "unload",   "id": n}
      {"type": "shutdown", "id": n}

    Host -> parent
      {"type": "progress", "id": n, ...}
      {"type": "token",    "id": n, "text": str}
      {"type": "ready",    "id": n, "active_gpu_layers": int, "offload_mode": str}
      {"type": "result",   "id": n, "text": str, "tokens": int|None,
                           "seconds": float, "tokens_per_second": float|None}
      {"type": "test_result", "id": n, ...same fields as result...}
      {"type": "pong",     "id": n}
      {"type": "unloaded", "id": n}
      {"type": "bye",      "id": n}
      {"type": "error",    "id": n, "kind": str, "message": str}

``llama_cpp`` is imported lazily inside the load path so this module (and the
test suite) can be imported on machines without the CUDA wheel installed.
"""

from __future__ import annotations

import gc
import inspect
import os
import time
from typing import Any, Callable, Dict, List, Optional


GGUF_MAGIC = b"GGUF"
DEFAULT_MIN_GGUF_BYTES = 1024 * 1024
_OOM_MARKERS = (
    "out of memory",
    "cuda out of memory",
    "failed to allocate",
    "allocation failed",
    "ggml_cuda",
    "cublas",
    "cuda error",
)


class ModelHostError(RuntimeError):
    """Error raised by the model host, tagged so the parent can react."""

    def __init__(self, message: str, kind: str = "runtime", details: Optional[dict] = None):
        super().__init__(message)
        self.kind = kind
        self.details = details or {}


class ModelCancelledError(ModelHostError):
    def __init__(self, message: str = "Operation cancelled."):
        super().__init__(message, kind="cancelled")


def is_oom_message(message: str) -> bool:
    text = (message or "").lower()
    if "out of memory" in text or "cuda" in text and "memory" in text:
        return True
    return any(marker in text for marker in _OOM_MARKERS) and (
        "memory" in text or "alloc" in text or "cuda" in text or "ggml" in text
    )


def validate_gguf_file(path: str, minimum_bytes: int = DEFAULT_MIN_GGUF_BYTES) -> tuple[bool, str]:
    """Validate extension, size, and the GGUF magic header of one file."""

    if not path or not os.path.isfile(path):
        return False, f"Model file not found: {path}"
    if not path.lower().endswith(".gguf"):
        return False, f"Not a .gguf file: {path}"
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        return False, f"Could not stat model file {path}: {exc}"
    if size < max(0, int(minimum_bytes)):
        return False, (
            f"Model file is too small ({size} bytes); it may be an incomplete copy: {path}"
        )
    try:
        with open(path, "rb") as handle:
            magic = handle.read(4)
    except OSError as exc:
        return False, f"Could not read model file {path}: {exc}"
    if magic != GGUF_MAGIC:
        return False, f"Invalid GGUF header in {path} (expected b'GGUF')."
    return True, ""


def _unique_layer_attempts(settings: Dict[str, Any]) -> List[int]:
    preferred = settings.get("n_gpu_layers", -1)
    fallbacks = settings.get("fallback_gpu_layers") or []
    attempts: List[int] = []
    for value in [preferred, *fallbacks]:
        try:
            layer_count = int(value)
        except (TypeError, ValueError):
            continue
        if layer_count not in attempts:
            attempts.append(layer_count)
    return attempts or [-1]


class ModelHost:
    """Owns one llama.cpp model. Runs in the child process by default."""

    def __init__(self) -> None:
        self.model: Any = None
        self.loaded_path: Optional[str] = None
        self.settings: Dict[str, Any] = {}
        self.active_gpu_layers: Optional[int] = None
        self.offload_mode: Optional[str] = None

    # ------------------------------------------------------------------ #
    # Loading
    # ------------------------------------------------------------------ #
    def _llama_kwargs(self, path: str, settings: Dict[str, Any], n_gpu_layers: int,
                      include_flash_attn: bool = True) -> Dict[str, Any]:
        from llama_cpp import Llama  # local import: optional on dev machines

        candidates: Dict[str, Any] = {
            "model_path": path,
            "n_ctx": int(settings.get("n_ctx", 4096)),
            "n_gpu_layers": int(n_gpu_layers),
            "n_batch": int(settings.get("n_batch", 512)),
            "n_ubatch": int(settings.get("n_ubatch", settings.get("n_batch", 512))),
            "n_threads": int(settings.get("n_threads", 6)),
            "verbose": False,
            "seed": -1,
        }
        if include_flash_attn and settings.get("flash_attn"):
            candidates["flash_attn"] = True
        if settings.get("use_mmap") is not None:
            candidates["use_mmap"] = bool(settings["use_mmap"])
        if settings.get("use_mlock") is not None:
            candidates["use_mlock"] = bool(settings["use_mlock"])
        chat_format = settings.get("chat_format")
        if chat_format:
            candidates["chat_format"] = str(chat_format)

        try:
            parameters = inspect.signature(Llama.__init__).parameters
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return candidates
        if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
            return candidates
        return {key: value for key, value in candidates.items() if key in parameters}

    def load(
        self,
        path: str,
        settings: Optional[Dict[str, Any]] = None,
        progress: Optional[Callable[..., None]] = None,
    ) -> Dict[str, Any]:
        """Load ``path`` trying each configured GPU-layer attempt in order."""

        settings = dict(settings or {})
        minimum = int(settings.get("minimum_gguf_bytes", DEFAULT_MIN_GGUF_BYTES))
        valid, error = validate_gguf_file(path, minimum)
        if not valid:
            raise ModelHostError(error, kind="invalid_model")

        self.unload()
        attempts = _unique_layer_attempts(settings)
        last_error: Optional[Exception] = None

        for attempt_index, n_gpu_layers in enumerate(attempts):
            if progress:
                progress(
                    percent=20 + int(40 * (attempt_index / max(1, len(attempts)))),
                    message=f"Loading {os.path.basename(path)} (n_gpu_layers={n_gpu_layers})",
                    attempt=attempt_index + 1,
                    attempts=len(attempts),
                    n_gpu_layers=n_gpu_layers,
                    kind="loading",
                )
            model = None
            try:
                try:
                    kwargs = self._llama_kwargs(path, settings, n_gpu_layers, True)
                    from llama_cpp import Llama

                    model = Llama(**kwargs)
                except TypeError as exc:
                    # Older builds (or unsupported architectures) may reject
                    # flash attention; retry this attempt without it.
                    if "flash" not in str(exc).lower():
                        raise
                    kwargs = self._llama_kwargs(path, settings, n_gpu_layers, False)
                    from llama_cpp import Llama

                    model = Llama(**kwargs)
            except ImportError as exc:
                raise ModelHostError(
                    "llama_cpp is not installed. Install the CUDA-enabled "
                    f"llama-cpp-python wheel first. ({exc})",
                    kind="missing_dependency",
                ) from exc
            except Exception as exc:  # noqa: BLE001 - classified for the manager
                last_error = exc
                try:
                    del model
                except Exception:
                    pass
                model = None
                gc.collect()
                if is_oom_message(str(exc)) and attempt_index < len(attempts) - 1:
                    if progress:
                        progress(
                            percent=20 + int(40 * ((attempt_index + 1) / max(1, len(attempts)))),
                            message=(
                                "CUDA/VRAM ran out of memory; retrying with fewer "
                                f"GPU layers. ({exc})"
                            ),
                            attempt=attempt_index + 1,
                            attempts=len(attempts),
                            n_gpu_layers=n_gpu_layers,
                            kind="oom_retry",
                        )
                    continue
                kind = "oom" if is_oom_message(str(exc)) else "load_failed"
                raise ModelHostError(
                    f"Failed to load {os.path.basename(path)} with n_gpu_layers={n_gpu_layers}: {exc}",
                    kind=kind,
                ) from exc

            self.model = model
            self.loaded_path = path
            self.settings = settings
            self.active_gpu_layers = int(n_gpu_layers)
            self.offload_mode = "full" if int(n_gpu_layers) == -1 else "partial"
            if progress:
                progress(
                    percent=90,
                    message=f"Loaded with n_gpu_layers={n_gpu_layers} ({self.offload_mode} GPU offload).",
                    attempt=attempt_index + 1,
                    attempts=len(attempts),
                    n_gpu_layers=n_gpu_layers,
                    kind="loaded",
                )
            return {
                "active_gpu_layers": self.active_gpu_layers,
                "offload_mode": self.offload_mode,
            }

        raise ModelHostError(
            f"Failed to load {path} after {len(attempts)} attempt(s): {last_error}",
            kind="oom" if last_error and is_oom_message(str(last_error)) else "load_failed",
        )

    # ------------------------------------------------------------------ #
    # Generation
    # ------------------------------------------------------------------ #
    def _check_cancel(self, should_cancel: Optional[Callable[[], bool]]) -> None:
        if should_cancel is not None and should_cancel():
            raise ModelCancelledError()

    @staticmethod
    def _chunk_text(chunk: Any) -> str:
        if not isinstance(chunk, dict):
            return ""
        choices = chunk.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return ""
        delta = choices[0].get("delta") or {}
        if isinstance(delta, dict) and delta.get("content"):
            return str(delta["content"])
        message = choices[0].get("message") or {}
        if isinstance(message, dict) and message.get("content"):
            return str(message["content"])
        return str(choices[0].get("text") or "")

    def _count_tokens(self, text: str) -> Optional[int]:
        if self.model is None or not hasattr(self.model, "tokenize"):
            return None
        try:
            return len(self.model.tokenize(text.encode("utf-8"), add_bos=False, special=False))
        except Exception:
            return None

    def generate(
        self,
        messages: List[Dict[str, str]],
        params: Optional[Dict[str, Any]] = None,
        token_callback: Optional[Callable[[str], None]] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        if self.model is None:
            raise ModelHostError("No model is currently loaded.", kind="no_model")
        self._check_cancel(should_cancel)

        params = dict(params or {})
        temperature = float(params.get("temperature", 0.7))
        top_p = float(params.get("top_p", 0.9))
        max_tokens = int(params.get("max_tokens", 1024))
        stream = bool(params.get("stream", True))

        started = time.perf_counter()
        parts: List[str] = []
        usage_tokens: Optional[int] = None

        if stream:
            completion = self.model.create_chat_completion(
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                top_p=top_p,
                stream=True,
            )
            for chunk in completion:
                self._check_cancel(should_cancel)
                if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                    usage_tokens = usage.get("completion_tokens") or usage.get("total_tokens")
                text = self._chunk_text(chunk)
                if text:
                    parts.append(text)
                    if token_callback:
                        token_callback(text)
        else:
            completion = self.model.create_chat_completion(
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                top_p=top_p,
                stream=False,
            )
            text = ""
            if isinstance(completion, dict):
                choices = completion.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    message = choices[0].get("message") or {}
                    text = str(message.get("content") or choices[0].get("text") or "")
                usage = completion.get("usage") or {}
                if isinstance(usage, dict):
                    usage_tokens = usage.get("completion_tokens") or usage.get("total_tokens")
            if text:
                parts.append(text)
                if token_callback:
                    token_callback(text)

        seconds = max(time.perf_counter() - started, 0.001)
        full_text = "".join(parts)
        token_count = usage_tokens if usage_tokens else self._count_tokens(full_text)
        return {
            "text": full_text,
            "tokens": int(token_count) if token_count else None,
            "seconds": round(seconds, 3),
            "tokens_per_second": round(float(token_count) / seconds, 2) if token_count else None,
        }

    def test(
        self,
        token_callback: Optional[Callable[[str], None]] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        return self.generate(
            messages=[{"role": "user", "content": "Reply with exactly: OK"}],
            params={"temperature": 0.0, "top_p": 1.0, "max_tokens": 16, "stream": True},
            token_callback=token_callback,
            should_cancel=should_cancel,
        )

    # ------------------------------------------------------------------ #
    # Unload
    # ------------------------------------------------------------------ #
    def unload(self) -> None:
        if self.model is not None:
            try:
                del self.model
            except Exception:
                pass
            self.model = None
        self.loaded_path = None
        self.active_gpu_layers = None
        self.offload_mode = None
        gc.collect()
        try:
            import torch  # type: ignore

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass


def serve_connection(connection) -> None:
    """Serve one parent connection until shutdown or EOF."""

    host = ModelHost()

    def send(payload: Dict[str, Any]) -> bool:
        try:
            connection.send(payload)
            return True
        except (BrokenPipeError, OSError):
            return False

    while True:
        try:
            message = connection.recv()
        except (EOFError, OSError):
            break
        if not isinstance(message, dict):
            continue

        msg_type = str(message.get("type", ""))
        msg_id = message.get("id")
        try:
            if msg_type == "ping":
                if not send({"type": "pong", "id": msg_id}):
                    break
            elif msg_type == "load":
                def progress(**fields: Any) -> None:
                    payload = {"type": "progress", "id": msg_id}
                    payload.update(fields)
                    send(payload)

                result = host.load(
                    str(message.get("path", "")),
                    dict(message.get("settings") or {}),
                    progress=progress,
                )
                if not send({"type": "ready", "id": msg_id, **result}):
                    break
            elif msg_type == "generate":
                def token(text: str) -> None:
                    send({"type": "token", "id": msg_id, "text": text})

                result = host.generate(
                    list(message.get("messages") or []),
                    dict(message.get("params") or {}),
                    token_callback=token,
                )
                if not send({"type": "result", "id": msg_id, **result}):
                    break
            elif msg_type == "test":
                def token(text: str) -> None:
                    send({"type": "token", "id": msg_id, "text": text})

                result = host.test(token_callback=token)
                if not send({"type": "test_result", "id": msg_id, **result}):
                    break
            elif msg_type == "unload":
                host.unload()
                if not send({"type": "unloaded", "id": msg_id}):
                    break
            elif msg_type == "shutdown":
                host.unload()
                send({"type": "bye", "id": msg_id})
                break
            else:
                if not send({
                    "type": "error",
                    "id": msg_id,
                    "kind": "protocol",
                    "message": f"Unknown model-host command: {msg_type}",
                }):
                    break
        except ModelHostError as exc:
            if not send({
                "type": "error",
                "id": msg_id,
                "kind": exc.kind,
                "message": str(exc),
                "details": exc.details,
            }):
                break
        except Exception as exc:  # noqa: BLE001 - report instead of dying silently
            kind = "oom" if is_oom_message(str(exc)) else "runtime"
            if not send({"type": "error", "id": msg_id, "kind": kind, "message": str(exc)}):
                break

    try:
        host.unload()
    finally:
        try:
            connection.close()
        except OSError:
            pass


def run_host(connection) -> None:
    """Multiprocessing target: serve a single parent connection."""

    serve_connection(connection)
