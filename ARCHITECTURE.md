# Architecture
- `crates/core`: model role detection, GGUF header check, mode commands (unit tested, no native deps).
- `src-tauri/src/engine.rs`: one worker thread owns at most one model. Switching drops it before loading.
  Load fallback is 32 → 24 → 16 → 0 GPU layers. Context is fixed at 4096 and created per reply.
- `src-tauri/src/main.rs`: commands, models folder, global hotkey.
- `ui/index.html`: static chat UI, no Node toolchain.

Limits: inference is in-process, so a native llama.cpp crash or abort closes the app.
The status line shows requested layers, not measured VRAM use.
