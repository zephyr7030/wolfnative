use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct AppConfig {
    pub repo_dir: String,
    pub selected_profile: String,
    pub game_dir: String,
    pub dxbc_dir: String,
    pub python_exe: String,
    pub metal_bin: String,
    pub memory_model: String,
}

impl Default for AppConfig {
    fn default() -> Self {
        Self {
            repo_dir: detect_bundled_toolchain(),
            selected_profile: String::new(),
            game_dir: String::new(),
            dxbc_dir: String::new(),
            python_exe: detect_python(),
            metal_bin: [
                r"C:\Program Files\Metal Developer Tools\bin",
                r"C:\Program Files (x86)\Metal Developer Tools\bin",
            ]
            .into_iter()
            .find(|p| Path::new(p).is_dir())
            .unwrap_or_default()
            .into(),
            memory_model: "tso".to_string(),
        }
    }
}

pub fn config_path() -> PathBuf {
    if let Some(root) = crate::portable::data_root() {
        return root.join("config.json");
    }
    let base = dirs::config_dir().unwrap_or_else(|| PathBuf::from("."));
    base.join("wolfnative").join("config.json")
}

pub fn load_config() -> AppConfig {
    let p = config_path();
    let mut cfg = if let Ok(raw) = fs::read_to_string(&p) {
        serde_json::from_str::<AppConfig>(&raw).unwrap_or_default()
    } else {
        AppConfig::default()
    };
    fill_empty_with_detected(&mut cfg);
    cfg
}

pub fn save_config(cfg: &AppConfig) -> Result<(), String> {
    let p = config_path();
    if let Some(parent) = p.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("无法创建配置目录: {e}"))?;
    }
    let json = serde_json::to_string_pretty(cfg).map_err(|e| format!("序列化配置失败: {e}"))?;
    fs::write(&p, json).map_err(|e| format!("写入配置失败: {e}"))
}

fn fill_empty_with_detected(cfg: &mut AppConfig) {
    let def = AppConfig::default();
    // 内置组件的路径随程序位置变化（绿色版可能被移动），保存的路径失效时重新探测
    refill_missing(&mut cfg.repo_dir, def.repo_dir);
    refill_missing(&mut cfg.python_exe, def.python_exe);
    if cfg.metal_bin.trim().is_empty() { cfg.metal_bin = def.metal_bin; }
    if cfg.memory_model.trim().is_empty() { cfg.memory_model = def.memory_model; }
}

fn refill_missing(path: &mut String, detected: String) {
    if !detected.is_empty() && (path.trim().is_empty() || !Path::new(path.as_str()).exists()) {
        *path = detected;
    }
}

/// 随包组件目录 runtime/（python、llvm、bin、ios、host）
pub fn runtime_dir() -> PathBuf {
    search_roots()
        .into_iter()
        .map(|r| r.join("runtime"))
        .find(|d| d.join("ios").join("runtime.json").is_file())
        .unwrap_or_else(|| PathBuf::from("runtime"))
}

fn search_roots() -> Vec<PathBuf> {
    // 绿色版只用自己解出的组件
    if let Some(root) = crate::portable::data_root() {
        return vec![root];
    }
    let mut roots = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        let mut cur = exe.parent();
        for _ in 0..4 {
            if let Some(dir) = cur {
                roots.push(dir.to_path_buf());
                cur = dir.parent();
            }
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        roots.push(cwd.clone());
        if let Some(p) = cwd.parent() {
            roots.push(p.to_path_buf());
        }
    }
    roots
}

fn detect_bundled_file(parts: &[&str]) -> String {
    for root in search_roots() {
        let mut p = root;
        for part in parts {
            p = p.join(part);
        }
        if p.is_file() {
            return p.to_string_lossy().to_string();
        }
    }
    String::new()
}

fn detect_bundled_toolchain() -> String {
    for root in search_roots() {
        let c = root.join("toolchain");
        if c.join("tools").join("x2build.py").is_file() {
            return c.to_string_lossy().to_string();
        }
    }
    String::new()
}

fn detect_python() -> String {
    let bundled = detect_bundled_file(if cfg!(target_os = "windows") {
        &["runtime", "python", "python.exe"]
    } else {
        &["runtime", "python", "bin", "python3"]
    });
    if !bundled.is_empty() {
        return bundled;
    }
    #[cfg(target_os = "windows")]
    {
        if let Ok(local) = std::env::var("LOCALAPPDATA") {
            for v in ["Python313", "Python312"] {
                let p = PathBuf::from(&local).join("Programs").join("Python").join(v).join("python.exe");
                if p.exists() {
                    return p.to_string_lossy().to_string();
                }
            }
        }
        if let Ok(out) = std::process::Command::new("py")
            .args(["-3.13", "-c", "import sys; print(sys.executable)"])
            .output()
        {
            if out.status.success() {
                let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
                if !s.is_empty() && Path::new(&s).exists() {
                    return s;
                }
            }
        }
    }
    if cfg!(target_os = "windows") { "python" } else { "python3" }.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_config_has_sane_values() {
        let cfg = AppConfig::default();
        assert_eq!(cfg.memory_model, "tso");
    }
}
