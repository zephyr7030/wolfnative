use crate::config::AppConfig;
use serde::{Deserialize, Serialize};
use std::io::{BufRead, BufReader, Read};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use tauri::{AppHandle, Emitter};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x08000000;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BuildRequest {
    pub stage: String, // "catalog" | "lift" | "dump" | "shaders" | "ios" | "import" | "pack" | "all"
    pub profile_id: String,
    pub cfg: AppConfig,
}

#[derive(Debug, Clone, Serialize)]
pub struct LogEvent {
    pub line: String,
    pub level: String, // "info" | "stdout" | "stderr" | "error" | "ok"
}

#[derive(Debug, Clone, Serialize)]
pub struct StageEvent {
    pub stage: String,
    pub status: String, // "running" | "done" | "error" | "cancelled"
    pub message: String,
}

pub struct RunnerState {
    pub pid: Arc<Mutex<Option<u32>>>,
    pub cancel: Arc<AtomicBool>,
    pub busy: Arc<AtomicBool>,
}

impl Default for RunnerState {
    fn default() -> Self {
        Self {
            pid: Arc::new(Mutex::new(None)),
            cancel: Arc::new(AtomicBool::new(false)),
            busy: Arc::new(AtomicBool::new(false)),
        }
    }
}

fn emit_log(app: &AppHandle, level: &str, line: impl Into<String>) {
    let _ = app.emit(
        "build-log",
        LogEvent {
            line: line.into(),
            level: level.to_string(),
        },
    );
}

fn emit_stage(app: &AppHandle, stage: &str, status: &str, message: impl Into<String>) {
    let _ = app.emit(
        "build-stage",
        StageEvent {
            stage: stage.to_string(),
            status: status.to_string(),
            message: message.into(),
        },
    );
}

pub fn cancel_current(state: &RunnerState) -> Result<(), String> {
    state.cancel.store(true, Ordering::SeqCst);
    let pid = *state.pid.lock().map_err(|_| "状态锁失败")?;
    if let Some(p) = pid {
        #[cfg(target_os = "windows")]
        {
            let mut cmd = Command::new("taskkill");
            cmd.args(["/T", "/F", "/PID", &p.to_string()]);
            cmd.creation_flags(CREATE_NO_WINDOW);
            let _ = cmd.status();
        }
        #[cfg(not(target_os = "windows"))]
        {
            // 构建进程自成一组，连同它启动的编译器一起结束
            let _ = Command::new("kill").args(["-TERM", "--", &format!("-{p}")]).status();
        }
    }
    Ok(())
}

fn decode_line(bytes: &[u8]) -> String {
    if let Ok(s) = std::str::from_utf8(bytes) {
        return s.trim_end_matches(&['\r', '\n'][..]).to_string();
    }
    let (cow, _, _) = encoding_rs::GBK.decode(bytes);
    cow.trim_end_matches(&['\r', '\n'][..]).to_string()
}

/// 逐行转发输出，结束后返回最后一行非空内容
fn spawn_stream_reader<R: Read + Send + 'static>(reader: R, app: AppHandle, level: &'static str) -> thread::JoinHandle<String> {
    thread::spawn(move || {
        let mut br = BufReader::new(reader);
        let mut buf = Vec::new();
        let mut last = String::new();
        loop {
            buf.clear();
            match br.read_until(b'\n', &mut buf) {
                Ok(0) => break,
                Ok(_) => {
                    let line = decode_line(&buf);
                    if !line.is_empty() {
                        emit_log(&app, level, line.clone());
                        last = line;
                    }
                }
                Err(_) => break,
            }
        }
        last
    })
}

fn stage_label(stage: &str) -> &str {
    match stage {
        "catalog" => "函数分析",
        "lift" => "代码转换",
        "dump" => "导出着色器",
        "shaders" => "转换着色器",
        "ios" => "打包 IPA",
        "import" => "导入游戏数据",
        "pack" => "导出资源包",
        _ => stage,
    }
}

/// 检查所选程序能否移植；可以时写入配置。返回 tools/new_profile.py 的 JSON 结果
pub fn new_profile(cfg: &AppConfig, exe: &str) -> Result<serde_json::Value, String> {
    let repo = Path::new(&cfg.repo_dir);
    let mut cmd = Command::new(&cfg.python_exe);
    cmd.arg("-B").arg("-I").arg(repo.join("tools").join("new_profile.py")).arg(exe).current_dir(repo);
    #[cfg(target_os = "windows")]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let out = cmd.output().map_err(|e| format!("启动检查失败: {e}"))?;
    let text = String::from_utf8_lossy(&out.stdout);
    serde_json::from_str(text.trim()).map_err(|_| {
        let err = String::from_utf8_lossy(&out.stderr);
        format!("检查失败：{}", err.lines().last().unwrap_or("没有输出"))
    })
}

fn run_single_stage(app: &AppHandle, state: &RunnerState, req: &BuildRequest, stage: &str) -> Result<(), String> {
    if state.cancel.load(Ordering::SeqCst) {
        return Err("CANCELLED".into());
    }
    let repo = Path::new(&req.cfg.repo_dir);
    emit_stage(app, stage, "running", format!("运行阶段: {stage}"));
    emit_log(app, "info", format!("开始 [{stage}] ({})", req.profile_id));

    let mut cmd = Command::new(&req.cfg.python_exe);
    cmd.args(["-u", "-B"])
        .arg(repo.join("tools").join("program.py"))
        .args([req.profile_id.as_str(), stage, "--memory-model", req.cfg.memory_model.as_str()])
        .arg("--runtime")
        .arg(crate::config::runtime_dir())
        .current_dir(repo)
        .env("PYTHONUTF8", "1")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (option, value) in [("--dir", &req.cfg.game_dir), ("--dxbc", &req.cfg.dxbc_dir), ("--metal", &req.cfg.metal_bin)] {
        if !value.trim().is_empty() {
            cmd.arg(option).arg(value.trim());
        }
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    #[cfg(target_os = "windows")]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let mut child = cmd.spawn().map_err(|e| format!("启动构建进程失败: {e}"))?;
    {
        let mut pid_guard = state.pid.lock().map_err(|_| "状态锁失败")?;
        *pid_guard = Some(child.id());
    }

    let out_h = child.stdout.take().map(|s| spawn_stream_reader(s, app.clone(), "stdout"));
    let err_h = child.stderr.take().map(|s| spawn_stream_reader(s, app.clone(), "stderr"));

    let status = child.wait().map_err(|e| format!("等待子进程失败: {e}"));
    if let Ok(mut pid_guard) = state.pid.lock() {
        *pid_guard = None;
    }
    if let Some(h) = out_h { let _ = h.join(); }
    let last_error = err_h.and_then(|h| h.join().ok()).unwrap_or_default();

    if state.cancel.load(Ordering::SeqCst) {
        emit_stage(app, stage, "cancelled", "已取消");
        return Err("CANCELLED".into());
    }

    match status {
        Ok(s) if s.success() => {
            emit_log(app, "ok", format!("完成 [{stage}]"));
            emit_stage(app, stage, "done", format!("{stage} 完成"));
            Ok(())
        }
        Ok(s) => {
            let code = s.code().unwrap_or(-1);
            emit_log(app, "error", format!("失败 [{stage}]（退出码 {code}）"));
            // 工具以一行中文说明失败原因时直接显示；其余情况只报阶段，详情见日志
            let message = if last_error.chars().any(|c| ('\u{4e00}'..='\u{9fff}').contains(&c)) {
                last_error
            } else {
                format!("{} 失败（{code}）", stage_label(stage))
            };
            emit_stage(app, stage, "error", &message);
            Err(message)
        }
        Err(e) => {
            emit_log(app, "error", &e);
            emit_stage(app, stage, "error", &e);
            Err(e)
        }
    }
}

pub fn start_build(app: AppHandle, state: &RunnerState, req: BuildRequest) -> Result<(), String> {
    if state.busy.swap(true, Ordering::SeqCst) {
        return Err("当前已有构建任务在运行".into());
    }
    state.cancel.store(false, Ordering::SeqCst);

    let pid = state.pid.clone();
    let cancel = state.cancel.clone();
    let busy = state.busy.clone();

    thread::spawn(move || {
        let local_state = RunnerState { pid, cancel, busy: busy.clone() };
        let stages: Vec<&str> = if req.stage == "all" {
            vec!["catalog", "lift", "dump", "shaders", "ios"]
        } else {
            vec![req.stage.as_str()]
        };

        let mut all_ok = true;
        for st in stages {
            if let Err(e) = run_single_stage(&app, &local_state, &req, st) {
                if e == "CANCELLED" {
                    emit_log(&app, "info", "已终止");
                }
                all_ok = false;
                break;
            }
        }
        if all_ok {
            emit_stage(&app, "pipeline", "done", match req.stage.as_str() {
                "import" => "游戏数据已导入",
                "pack" => "资源包已导出",
                _ => "IPA 已生成",
            });
        }
        busy.store(false, Ordering::SeqCst);
    });

    Ok(())
}
