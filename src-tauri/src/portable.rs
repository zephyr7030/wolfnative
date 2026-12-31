//! 单文件绿色版：工具链与运行时压在 exe 里，首次启动解到 exe 旁边的 `WolfNative-data/`（macOS：用户的 Application Support）。
//! 配置、WebView 缓存和构建产物也都在这个目录，删掉 exe 和它就等于卸载。

use std::path::PathBuf;

#[cfg(feature = "portable")]
const DATA_DIR: &str = "WolfNative-data";

/// 绿色版的数据目录；非绿色版返回 None。
#[cfg(feature = "portable")]
pub fn data_root() -> Option<PathBuf> {
    use std::sync::OnceLock;
    static ROOT: OnceLock<PathBuf> = OnceLock::new();
    Some(
        ROOT.get_or_init(|| {
            // macOS 的应用包带签名，不能往里写，组件放在 ~/Library/Application Support
            let beside = std::env::current_exe()
                .ok()
                .filter(|_| !cfg!(target_os = "macos"))
                .and_then(|e| e.parent().map(|p| p.join(DATA_DIR)));
            if let Some(dir) = beside {
                if writable(&dir) {
                    return dir;
                }
            }
            // exe 所在位置只读时退到用户目录
            dirs::data_local_dir()
                .unwrap_or_else(std::env::temp_dir)
                .join(DATA_DIR)
        })
        .clone(),
    )
}

#[cfg(not(feature = "portable"))]
pub fn data_root() -> Option<PathBuf> {
    None
}

#[cfg(feature = "portable")]
fn writable(dir: &std::path::Path) -> bool {
    let probe = dir.join(".write-test");
    let ok = std::fs::create_dir_all(dir).is_ok() && std::fs::write(&probe, b"").is_ok();
    let _ = std::fs::remove_file(&probe);
    ok
}

/// 解出内置组件；已是当前版本时立即返回。
#[cfg(feature = "portable")]
pub fn prepare() -> Result<(), String> {
    static PAYLOAD: &[u8] = include_bytes!("../../build/payload.bin");
    static ID: &str = include_str!("../../build/payload.id");
    static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _guard = LOCK.lock().map_err(|_| "状态锁失败")?;
    extract(PAYLOAD, ID.trim(), &data_root().ok_or("无数据目录")?)
}

#[cfg(not(feature = "portable"))]
pub fn prepare() -> Result<(), String> {
    Ok(())
}

#[cfg(any(feature = "portable", test))]
fn extract(payload: &[u8], id: &str, root: &std::path::Path) -> Result<(), String> {
    use std::collections::HashSet;
    use std::fs;
    use std::path::{Component, Path};

    let id_file = root.join("payload.id");
    let list_file = root.join("payload.files");
    if fs::read_to_string(&id_file).map(|s| s.trim() == id).unwrap_or(false) {
        return Ok(());
    }
    let corrupt = || "内置组件数据损坏".to_string();
    if payload.get(..8) != Some(b"WNPK0001") {
        return Err(corrupt());
    }
    let len = u64::from_le_bytes(payload.get(8..16).ok_or_else(corrupt)?.try_into().map_err(|_| corrupt())?) as usize;
    let end = 16usize.checked_add(len).ok_or_else(corrupt)?;
    let index: Vec<(String, u64, usize)> =
        serde_json::from_slice(payload.get(16..end).ok_or_else(corrupt)?).map_err(|_| corrupt())?;

    // 更新期间没有有效标识：中途退出时下次启动会重新解包
    let _ = fs::remove_file(&id_file);
    let relative = |p: &str| Path::new(p).components().all(|c| matches!(c, Component::Normal(_)));

    let mut at = end;
    let mut jobs = Vec::with_capacity(index.len());
    for (path, size, packed) in &index {
        let next = at.checked_add(*packed).ok_or_else(corrupt)?;
        let data = payload.get(at..next).ok_or_else(corrupt)?;
        if !relative(path) {
            return Err(corrupt());
        }
        jobs.push((path.as_str(), *size, data));
        at = next;
    }

    let write_one = |(path, size, data): &(&str, u64, &[u8])| -> Result<(), String> {
        let target = root.join(path);
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("创建目录失败 {}: {e}", parent.display()))?;
        }
        let mut out = fs::File::create(&target).map_err(|e| format!("写入失败 {}: {e}", target.display()))?;
        let n = std::io::copy(&mut flate2::read::ZlibDecoder::new(*data), &mut out)
            .map_err(|e| format!("解包失败 {}: {e}", target.display()))?;
        if n != *size {
            return Err(corrupt());
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            if path.starts_with("runtime/") {
                let _ = fs::set_permissions(&target, fs::Permissions::from_mode(0o755));
            }
        }
        Ok(())
    };
    let next_job = std::sync::atomic::AtomicUsize::new(0);
    let workers = std::thread::available_parallelism().map(|n| n.get().min(8)).unwrap_or(4);
    std::thread::scope(|s| {
        let handles: Vec<_> = (0..workers)
            .map(|_| {
                s.spawn(|| loop {
                    let i = next_job.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                    match jobs.get(i) {
                        Some(job) => write_one(job)?,
                        None => return Ok::<(), String>(()),
                    }
                })
            })
            .collect();
        handles
            .into_iter()
            .try_for_each(|h| h.join().map_err(|_| "解包线程异常".to_string())?)
    })?;

    // 只清理上一版由本程序解出、新版不再包含的文件；构建产物不在清单里，不受影响
    let keep: HashSet<&str> = index.iter().map(|(p, _, _)| p.as_str()).collect();
    if let Ok(old) = fs::read_to_string(&list_file) {
        for p in old.lines().filter(|p| !keep.contains(p) && relative(p)) {
            let _ = fs::remove_file(root.join(p));
        }
    }
    let list: Vec<&str> = index.iter().map(|(p, _, _)| p.as_str()).collect();
    fs::write(&list_file, list.join("\n")).map_err(|e| format!("写入清单失败: {e}"))?;
    fs::write(&id_file, id).map_err(|e| format!("写入版本标识失败: {e}"))
}

#[cfg(test)]
mod tests {
    use super::extract;
    use std::fs;
    use std::io::Write;

    fn pack(files: &[(&str, &[u8])]) -> Vec<u8> {
        let mut index = Vec::new();
        let mut body = Vec::new();
        for (p, d) in files {
            let mut e = flate2::write::ZlibEncoder::new(Vec::new(), flate2::Compression::fast());
            e.write_all(d).unwrap();
            let z = e.finish().unwrap();
            index.push((p.to_string(), d.len() as u64, z.len()));
            body.extend(z);
        }
        let idx = serde_json::to_vec(&index).unwrap();
        let mut out = b"WNPK0001".to_vec();
        out.extend((idx.len() as u64).to_le_bytes());
        out.extend(idx);
        out.extend(body);
        out
    }

    #[test]
    fn upgrade_replaces_own_files_and_keeps_products() {
        let root = std::env::temp_dir().join(format!("wolfnative_portable_{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        extract(&pack(&[("toolchain/a.py", b"one"), ("toolchain/old.py", b"x")]), "v1", &root).unwrap();
        fs::create_dir_all(root.join("toolchain/build/demo")).unwrap();
        fs::write(root.join("toolchain/build/demo/out.ipa"), b"product").unwrap();

        // 同一版本不重写
        fs::write(root.join("toolchain/a.py"), b"edited").unwrap();
        extract(&pack(&[("toolchain/a.py", b"one")]), "v1", &root).unwrap();
        assert_eq!(fs::read(root.join("toolchain/a.py")).unwrap(), b"edited");

        extract(&pack(&[("toolchain/a.py", b"two")]), "v2", &root).unwrap();
        assert_eq!(fs::read(root.join("toolchain/a.py")).unwrap(), b"two");
        assert!(!root.join("toolchain/old.py").exists());
        assert_eq!(fs::read(root.join("toolchain/build/demo/out.ipa")).unwrap(), b"product");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn rejects_damaged_or_escaping_payload() {
        let root = std::env::temp_dir().join(format!("wolfnative_portable_bad_{}", std::process::id()));
        assert!(extract(b"junk", "v", &root).is_err());
        assert!(extract(&pack(&[("../evil", b"x")]), "v", &root).is_err());
        let mut cut = pack(&[("a", b"hello hello hello")]);
        cut.truncate(cut.len() - 4);
        assert!(extract(&cut, "v", &root).is_err());
        assert!(!root.join("payload.id").exists());
        let _ = fs::remove_dir_all(&root);
    }
}
