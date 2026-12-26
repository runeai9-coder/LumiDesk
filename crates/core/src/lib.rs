use serde::Serialize;
use std::{fs, io::Read, path::Path};

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Slot { Orchestrator, Coder, Backup }

/// Guess the role from a filename; duplicate copies like "x (1).gguf" are ignored.
pub fn detect(name: &str) -> Option<Slot> {
    let n = name.to_lowercase();
    let stem = n.strip_suffix(".gguf")?;
    if stem.ends_with(')') && stem.contains(" (") { return None; }
    if n.contains("coder") { Some(Slot::Coder) }
    else if n.contains("phi") { Some(Slot::Backup) }
    else if n.contains("qwen") && n.contains("instruct") { Some(Slot::Orchestrator) }
    else { None }
}

pub fn valid_gguf(path: &Path) -> bool {
    let mut h = [0u8; 8];
    fs::File::open(path).and_then(|mut f| f.read_exact(&mut h)).is_ok()
        && &h[..4] == b"GGUF"
        && matches!(u32::from_le_bytes([h[4], h[5], h[6], h[7]]), 2 | 3)
}

/// Explicit mode commands only, so ordinary words never switch models.
pub fn command(text: &str) -> Option<Slot> {
    let t = text.trim().to_lowercase().replace(',', "");
    match t.trim_end_matches(['.', '!']) {
        "ember code mode" => Some(Slot::Coder),
        "ember general mode" => Some(Slot::Orchestrator),
        "ember backup" | "ember second opinion" => Some(Slot::Backup),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn roles() {
        assert_eq!(detect("Qwen2.5-7B-Instruct-Q4_K_M.gguf"), Some(Slot::Orchestrator));
        assert_eq!(detect("Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf"), Some(Slot::Coder));
        assert_eq!(detect("Phi-3.5-mini-instruct-Q4_K_M.gguf"), Some(Slot::Backup));
        assert_eq!(detect("Phi-3.5-mini-instruct-Q4_K_M (1).gguf"), None);
    }
    #[test]
    fn commands() {
        assert_eq!(command("Ember, code mode"), Some(Slot::Coder));
        assert_eq!(command("complete my shopping list"), None);
    }
    #[test]
    fn header() {
        let p = std::env::temp_dir().join("wf-header-test.gguf");
        fs::write(&p, b"GGUF\x03\0\0\0").unwrap();
        assert!(valid_gguf(&p));
        fs::write(&p, b"not a model").unwrap();
        assert!(!valid_gguf(&p));
    }
}
