use crate::config::{runtime_dir, AppConfig};
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::process::Command;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CheckItem {
    pub id: String,
    pub label: String,
    pub status: String, // "ok" | "error"
    pub hint: String,
}

/// 组件全部随包提供，缺失说明下载或解包不完整
pub fn run_doctor(cfg: &AppConfig) -> Vec<CheckItem> {
    let repo = Path::new(&cfg.repo_dir);
    let script = repo.join("tools").join("program.py");
    if cfg.repo_dir.trim().is_empty() || !script.is_file() {
        return vec![item("toolchain", "工具链", Some("组件不完整，请重新下载".into()))];
    }
    let mut cmd = Command::new(&cfg.python_exe);
    cmd.arg("-B").arg(&script).args(["-", "check", "--runtime"]).arg(runtime_dir()).env("PYTHONUTF8", "1").current_dir(repo);
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }
    let out = match cmd.output() {
        Ok(o) => o,
        Err(e) => return vec![item("python", "Python 运行时", Some(e.to_string()))],
    };
    let found = serde_json::from_slice::<serde_json::Value>(&out.stdout).ok();
    vec![match found.as_ref().and_then(|v| v["missing"].as_array()) {
        Some(list) if list.is_empty() => item("components", "内置组件", None),
        Some(list) => {
            let names: Vec<&str> = list.iter().filter_map(|v| v.as_str()).collect();
            item("components", "内置组件", Some(format!("缺少 {}，请重新下载", names.join("、"))))
        }
        None => {
            let err = String::from_utf8_lossy(&out.stderr);
            item("python", "Python 运行时", Some(err.lines().last().unwrap_or("无法运行").to_string()))
        }
    }]
}

fn item(id: &str, label: &str, problem: Option<String>) -> CheckItem {
    CheckItem {
        id: id.into(),
        label: label.into(),
        status: if problem.is_some() { "error" } else { "ok" }.into(),
        hint: problem.unwrap_or_default(),
    }
}
