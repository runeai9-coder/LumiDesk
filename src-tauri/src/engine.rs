//! One worker thread owns the only loaded model. Dropping it frees VRAM before the next load.
use llama_cpp_2::{context::params::LlamaContextParams, llama_backend::LlamaBackend,
    llama_batch::LlamaBatch, model::{params::LlamaModelParams, LlamaModel}, sampling::LlamaSampler};
use serde::{Deserialize, Serialize};
use std::{num::NonZeroU32, path::PathBuf, sync::{atomic::{AtomicBool, Ordering}, mpsc::Receiver, Arc}};
use tauri::{AppHandle, Emitter};
use wf_core::Slot;

const N_CTX: u32 = 4096;
const MAX_REPLY: usize = 1024;
const BATCH: usize = 512;

#[derive(Deserialize)]
pub struct Msg { role: String, content: String }
pub struct Job { pub slot: Slot, pub path: PathBuf, pub messages: Vec<Msg> }

#[derive(Serialize, Clone)]
struct Status { state: String }

fn status(app: &AppHandle, state: impl Into<String>) {
    let _ = app.emit("status", Status { state: state.into() });
}

fn prompt(slot: Slot, msgs: &[Msg]) -> String {
    let system = "You are Ember, a concise local assistant inside Water Flow. You cannot see the screen or control the computer in this version.";
    let turn = |role: &str, text: &str| {
        let text = text.replace("<|", "< |");
        if slot == Slot::Backup { format!("<|{role}|>\n{text}<|end|>\n") }
        else { format!("<|im_start|>{role}\n{text}<|im_end|>\n") }
    };
    let mut p = turn("system", system);
    for m in msgs { p += &turn(if m.role == "assistant" { "assistant" } else { "user" }, &m.content); }
    p += if slot == Slot::Backup { "<|assistant|>\n" } else { "<|im_start|>assistant\n" };
    p
}

struct Loaded { path: PathBuf, model: LlamaModel, layers: u32 }

fn load(backend: &LlamaBackend, path: PathBuf, app: &AppHandle) -> Result<Loaded, String> {
    let mut last = String::new();
    for layers in [32u32, 24, 16, 0] {
        status(app, format!("Loading with {layers} GPU layers…"));
        let params = LlamaModelParams::default().with_n_gpu_layers(layers);
        match LlamaModel::load_from_file(backend, &path, &params) {
            Ok(model) => {
                // Context allocation is where VRAM often runs out, so probe it too.
                let probe = model.new_context(backend, ctx_params()).map(drop).map_err(|e| e.to_string());
                match probe {
                    Ok(()) => return Ok(Loaded { path, model, layers }),
                    Err(e) => last = e,
                }
            }
            Err(e) => last = e.to_string(),
        }
    }
    Err(format!("Could not load the model: {last}"))
}

fn ctx_params() -> LlamaContextParams {
    LlamaContextParams::default().with_n_ctx(NonZeroU32::new(N_CTX)).with_n_batch(BATCH as u32)
}

fn generate(backend: &LlamaBackend, m: &Loaded, mut job: Job, app: &AppHandle, stop: &AtomicBool) -> Result<(), String> {
    let vocab = m.model.vocab();
    let tokens = loop {
        let t = vocab.tokenize(prompt(job.slot, &job.messages).as_bytes(), false, true);
        if t.len() + MAX_REPLY <= N_CTX as usize { break t; }
        if job.messages.len() <= 1 { return Err("That message is too long for the 4096-token context.".into()); }
        job.messages.remove(0);
    };
    let mut ctx = m.model.new_context(backend, ctx_params()).map_err(|e| e.to_string())?;
    let mut batch = LlamaBatch::new(BATCH, 1);
    let mut pos = 0;
    for (i, chunk) in tokens.chunks(BATCH).enumerate() {
        if stop.load(Ordering::SeqCst) { return Ok(()); }
        batch.clear();
        for (j, tok) in chunk.iter().enumerate() {
            let last = i * BATCH + j + 1 == tokens.len();
            batch.add(*tok, pos, &[0], last).map_err(|e| e.to_string())?;
            pos += 1;
        }
        ctx.decode(&mut batch).map_err(|e| e.to_string())?;
    }
    let seed = std::time::UNIX_EPOCH.elapsed().map(|d| d.subsec_nanos()).unwrap_or(1);
    let mut sampler = LlamaSampler::chain_simple([LlamaSampler::temp(0.7), LlamaSampler::top_p(0.9, 1), LlamaSampler::dist(seed)]);
    let mut bytes = Vec::new();
    for _ in 0..MAX_REPLY {
        if stop.load(Ordering::SeqCst) { break; }
        let tok = sampler.sample(&ctx, batch.n_tokens() - 1);
        if vocab.is_eog(tok) { break; }
        bytes.extend(vocab.token_to_piece(tok, false, None));
        // Hold back a partial UTF-8 character until the rest arrives.
        let ready = match std::str::from_utf8(&bytes) {
            Ok(_) => bytes.len(),
            Err(e) if e.error_len().is_none() => e.valid_up_to(),
            Err(_) => bytes.len(),
        };
        if ready > 0 {
            let text = String::from_utf8_lossy(&bytes[..ready]).into_owned();
            let _ = app.emit("token", text);
            bytes.drain(..ready);
        }
        batch.clear();
        batch.add(tok, pos, &[0], true).map_err(|e| e.to_string())?;
        pos += 1;
        ctx.decode(&mut batch).map_err(|e| e.to_string())?;
    }
    Ok(())
}

pub fn run(rx: Receiver<Job>, app: AppHandle, stop: Arc<AtomicBool>) {
    let backend = match LlamaBackend::init() {
        Ok(b) => b,
        Err(e) => return status(&app, format!("Engine failed to start: {e}")),
    };
    let mut current: Option<Loaded> = None;
    for job in rx {
        if current.as_ref().is_none_or(|c| c.path != job.path) {
            current = None; // unload first: only one model in VRAM
            match load(&backend, job.path.clone(), &app) {
                Ok(l) => current = Some(l),
                Err(e) => { let _ = app.emit("done", Some(e)); continue; }
            }
        }
        let Some(m) = current.as_ref() else { continue };
        let slot = job.slot;
        status(&app, format!("{slot:?} · {} GPU layers requested · thinking", m.layers));
        let result = generate(&backend, m, job, &app, &stop);
        status(&app, format!("{slot:?} · {} GPU layers requested · ready", m.layers));
        let _ = app.emit("done", result.err());
    }
}
