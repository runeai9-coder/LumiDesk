#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
mod engine;

use std::{fs, path::PathBuf, sync::{atomic::{AtomicBool, Ordering}, mpsc, Arc}};
use tauri::{Manager, State};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};
use wf_core::Slot;

struct App { tx: mpsc::Sender<engine::Job>, stop: Arc<AtomicBool>, models: PathBuf }

fn find(dir: &PathBuf, slot: Slot) -> Option<PathBuf> {
    let mut hits: Vec<PathBuf> = fs::read_dir(dir).ok()?.flatten().map(|e| e.path())
        .filter(|p| p.file_name().and_then(|n| n.to_str()).and_then(wf_core::detect) == Some(slot))
        .filter(|p| wf_core::valid_gguf(p))
        .collect();
    hits.sort();
    hits.into_iter().next()
}

#[tauri::command]
fn scan(app: State<App>) -> (String, Vec<(Slot, Option<String>)>) {
    let slots = [Slot::Orchestrator, Slot::Coder, Slot::Backup].into_iter()
        .map(|s| (s, find(&app.models, s).and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()))))
        .collect();
    (app.models.display().to_string(), slots)
}

// Async so that copying a multi-gigabyte file does not freeze the window.
#[tauri::command(async)]
fn import_model(app: State<App>, path: PathBuf) -> Result<(), String> {
    let name = path.file_name().ok_or("Not a file")?;
    if !wf_core::valid_gguf(&path) { return Err("Not a valid GGUF file".into()); }
    let target = app.models.join(name);
    if target.exists() { return Err("A model with this name is already imported".into()); }
    let part = target.with_extension("part");
    fs::copy(&path, &part).and_then(|_| fs::rename(&part, &target)).map_err(|e| {
        let _ = fs::remove_file(&part);
        format!("Import failed: {e}")
    })
}

#[tauri::command]
fn parse_command(text: String) -> Option<Slot> { wf_core::command(&text) }

#[tauri::command]
fn send(app: State<App>, mode: String, messages: Vec<engine::Msg>) -> Result<(), String> {
    let slot = match mode.as_str() { "coder" => Slot::Coder, "backup" => Slot::Backup, _ => Slot::Orchestrator };
    let path = find(&app.models, slot).ok_or(format!("No valid {slot:?} model in {}", app.models.display()))?;
    app.stop.store(false, Ordering::SeqCst);
    app.tx.send(engine::Job { slot, path, messages }).map_err(|_| "Engine is not running. Restart the app.".into())
}

#[tauri::command]
fn stop(app: State<App>) { app.stop.store(true, Ordering::SeqCst); }

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_global_shortcut::Builder::new().with_handler(|app, _, event| {
            if event.state() == ShortcutState::Pressed {
                if let Some(w) = app.get_webview_window("main") {
                    let _ = w.unminimize();
                    let _ = w.show();
                    let _ = w.set_focus();
                }
            }
        }).build())
        .setup(|app| {
            let models = app.path().data_dir()?.join("WaterFlow").join("models");
            fs::create_dir_all(&models)?;
            let (tx, rx) = mpsc::channel();
            let stop = Arc::new(AtomicBool::new(false));
            let (handle, flag) = (app.handle().clone(), stop.clone());
            std::thread::spawn(move || engine::run(rx, handle, flag));
            app.manage(App { tx, stop, models });
            // Another program may own the hotkey; the app still works without it.
            if let Err(e) = app.global_shortcut().register("ctrl+alt+space") { eprintln!("hotkey: {e}"); }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![scan, import_model, parse_command, send, stop])
        .run(tauri::generate_context!())
        .expect("failed to run Water Flow");
}
