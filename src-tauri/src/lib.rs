pub mod config;
pub mod doctor;
pub mod pipeline;
pub mod portable;
pub mod profiles;

use config::{load_config, save_config, AppConfig};
use doctor::{run_doctor, CheckItem};
use pipeline::{cancel_current, new_profile, start_build, BuildRequest, RunnerState};
use profiles::{scan_profiles, ProfileSummary};
use tauri::{AppHandle, State};

/// 绿色版首次启动时解出内置组件，其余情况立即返回
#[tauri::command]
async fn prepare_components() -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(portable::prepare)
        .await
        .map_err(|e| format!("准备组件任务异常: {e}"))?
}

#[tauri::command]
fn get_config() -> AppConfig {
    load_config()
}

#[tauri::command]
fn set_config(cfg: AppConfig) -> Result<(), String> {
    save_config(&cfg)
}

#[tauri::command]
fn list_profiles(repo_dir: String) -> Result<Vec<ProfileSummary>, String> {
    scan_profiles(&repo_dir)
}

#[tauri::command]
async fn doctor_check(cfg: AppConfig) -> Result<Vec<CheckItem>, String> {
    tauri::async_runtime::spawn_blocking(move || run_doctor(&cfg))
        .await
        .map_err(|e| format!("环境检测任务异常: {e}"))
}

#[tauri::command]
async fn add_program(cfg: AppConfig, exe: String) -> Result<serde_json::Value, String> {
    tauri::async_runtime::spawn_blocking(move || new_profile(&cfg, &exe))
        .await
        .map_err(|e| format!("检查任务异常: {e}"))?
}

#[tauri::command]
fn run_build_stage(app: AppHandle, state: State<'_, RunnerState>, req: BuildRequest) -> Result<(), String> {
    start_build(app, &state, req)
}

#[tauri::command]
fn cancel_build(state: State<'_, RunnerState>) -> Result<(), String> {
    cancel_current(&state)
}

#[tauri::command]
fn save_log_file(path: String, content: String) -> Result<(), String> {
    std::fs::write(&path, content).map_err(|e| format!("写入日志失败: {e}"))
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    // 绿色版的 WebView2 缓存也放进数据目录，不写用户目录
    #[cfg(target_os = "windows")]
    if let Some(root) = portable::data_root() {
        std::env::set_var("WEBVIEW2_USER_DATA_FOLDER", root.join("webview"));
    }
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .manage(RunnerState::default())
        .invoke_handler(tauri::generate_handler![
            prepare_components,
            get_config,
            set_config,
            list_profiles,
            doctor_check,
            add_program,
            run_build_stage,
            cancel_build,
            save_log_file,
        ])
        .run(tauri::generate_context!())
        .expect("error while running WolfNative");
}
