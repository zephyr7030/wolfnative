use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;
use toml::Value;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BuildEntry {
    pub module: String,
    pub pdb_guid: Option<String>,
    pub pdb_age: Option<u32>,
    pub file_version: Option<String>,
    pub timestamp: Option<u64>,
    pub size: Option<u64>,
    pub sha256: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProfileArtifacts {
    pub out_dir: String,
    pub has_catalog: bool,
    pub has_lift: bool,
    pub dxbc_count: usize,
    pub has_shader_pack: bool,
    pub shader_pack_size: u64,
    pub ipa_files: Vec<IpaInfo>,
    pub data_packs: Vec<IpaInfo>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IpaInfo {
    pub name: String,
    pub path: String,
    pub size: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProfileSummary {
    pub id: String,
    pub name: String,
    pub guest: String,
    pub main_module: String,
    pub aot_modules: Vec<String>,
    pub rom_dir: String,
    pub memory_model: String,
    pub fp_plain: bool,
    pub has_build_py: bool,
    pub builds: Vec<BuildEntry>,
    pub artifacts: ProfileArtifacts,
}

pub fn scan_profiles(repo_dir: &str) -> Result<Vec<ProfileSummary>, String> {
    let repo = Path::new(repo_dir);
    if repo_dir.trim().is_empty() {
        return Ok(Vec::new());
    }
    if !repo.exists() {
        return Err(format!("仓库目录不存在: {repo_dir}"));
    }
    let profiles_dir = repo.join("profiles");
    if !profiles_dir.is_dir() {
        return Ok(Vec::new()); // 尚未添加任何程序
    }

    let mut list = Vec::new();
    let entries = fs::read_dir(&profiles_dir).map_err(|e| format!("读取 profiles 失败: {e}"))?;
    for entry in entries.flatten() {
        let dir = entry.path();
        if !dir.is_dir() {
            continue;
        }
        let toml_path = dir.join("profile.toml");
        if !toml_path.is_file() {
            continue;
        }
        let id = entry.file_name().to_string_lossy().to_string();
        if let Ok(summary) = parse_profile(repo, &id, &dir, &toml_path) {
            list.push(summary);
        }
    }
    list.sort_by(|a, b| a.id.cmp(&b.id));
    Ok(list)
}

fn parse_profile(repo: &Path, id: &str, dir: &Path, toml_path: &Path) -> Result<ProfileSummary, String> {
    let raw = fs::read_to_string(toml_path).map_err(|e| format!("读取 {id}/profile.toml 失败: {e}"))?;
    let val: Value = toml::from_str(&raw).map_err(|e| format!("解析 {id}/profile.toml 失败: {e}"))?;
    let tbl = val.as_table().ok_or("profile.toml 根节点不是表")?;

    let get_str = |k: &str| tbl.get(k).and_then(|v| v.as_str()).unwrap_or("").to_string();
    let get_str_vec = |k: &str| {
        tbl.get(k)
            .and_then(|v| v.as_array())
            .map(|arr| arr.iter().filter_map(|i| i.as_str().map(|s| s.to_string())).collect())
            .unwrap_or_default()
    };

    let builds = tbl
        .get("build")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|b| b.as_table())
                .map(|bt| BuildEntry {
                    module: bt.get("module").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                    pdb_guid: bt.get("pdb_guid").and_then(|v| v.as_str()).map(|s| s.to_uppercase()),
                    pdb_age: bt.get("pdb_age").and_then(|v| v.as_integer()).map(|n| n as u32),
                    file_version: bt.get("file_version").and_then(|v| v.as_str()).map(|s| s.to_string()),
                    timestamp: bt.get("timestamp").and_then(|v| v.as_integer()).map(|n| n as u64),
                    size: bt.get("size").and_then(|v| v.as_integer()).map(|n| n as u64),
                    sha256: bt.get("sha256").and_then(|v| v.as_str()).map(|s| s.to_lowercase()),
                })
                .collect()
        })
        .unwrap_or_default();

    let name = {
        let n = get_str("name");
        if n.is_empty() { id.to_string() } else { n }
    };
    let memory_model = {
        let m = get_str("memory_model");
        if m.is_empty() { "ordered".to_string() } else { m }
    };

    Ok(ProfileSummary {
        id: id.to_string(),
        name,
        guest: get_str("guest"),
        main_module: get_str("main_module"),
        aot_modules: get_str_vec("aot_modules"),
        rom_dir: get_str("rom_dir"),
        memory_model,
        fp_plain: tbl.get("fp_plain").and_then(|v| v.as_bool()).unwrap_or(false),
        has_build_py: dir.join("build.py").is_file(),
        builds,
        artifacts: scan_artifacts(repo, id),
    })
}

pub fn scan_artifacts(repo: &Path, profile_id: &str) -> ProfileArtifacts {
    let out = repo.join("build").join(profile_id);
    let has_catalog = out.join("funcs.txt").is_file();
    let has_lift = out.join("gen").join("recomp_meta.json").is_file();
    let dump_dir = out.join("shader_dump");
    let dxbc_count = if dump_dir.is_dir() {
        fs::read_dir(&dump_dir)
            .map(|rd| {
                rd.flatten()
                    .filter(|e| {
                        e.path()
                            .extension()
                            .and_then(|s| s.to_str())
                            .map(|s| s.eq_ignore_ascii_case("dxbc"))
                            .unwrap_or(false)
                    })
                    .count()
            })
            .unwrap_or(0)
    } else {
        0
    };
    let pack = out.join("x2_shaders.pack");
    let (has_shader_pack, shader_pack_size) = if let Ok(m) = fs::metadata(&pack) {
        (m.is_file(), m.len())
    } else {
        (false, 0)
    };
    let mut ipa_files = Vec::new();
    let mut data_packs = Vec::new();
    if let Ok(rd) = fs::read_dir(&out) {
        for e in rd.flatten() {
            let p = e.path();
            let name = e.file_name().to_string_lossy().to_lowercase();
            let list = if name.ends_with(".ipa") {
                Some(&mut ipa_files)
            } else if name.ends_with("-data.zip") {
                Some(&mut data_packs)
            } else {
                None
            };
            if let Some(list) = list {
                if let Ok(m) = e.metadata() {
                    list.push(IpaInfo {
                        name: e.file_name().to_string_lossy().to_string(),
                        path: p.to_string_lossy().to_string(),
                        size: m.len(),
                    });
                }
            }
        }
    }
    ipa_files.sort_by(|a, b| a.name.cmp(&b.name));

    ProfileArtifacts {
        out_dir: out.to_string_lossy().to_string(),
        has_catalog,
        has_lift,
        dxbc_count,
        has_shader_pack,
        shader_pack_size,
        ipa_files,
        data_packs,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_synthetic_profile() {
        let tmp = std::env::temp_dir().join("wolfnative_test_profile");
        let pdir = tmp.join("profiles").join("demo");
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&pdir).unwrap();
        fs::write(
            pdir.join("profile.toml"),
            r#"
name = "demo"
guest = "win64"
rom_dir = "rom/demo"
main_module = "demo.exe"
aot_modules = ["mod1.dll"]
memory_model = "tso"
fp_plain = true

[[build]]
module = "demo.exe"
pdb_guid = "00112233445566778899aabbccddeeff"
pdb_age = 1
size = 1234
sha256 = "ABCDEF"
"#,
        )
        .unwrap();
        let res = scan_profiles(tmp.to_str().unwrap()).unwrap();
        assert_eq!(res.len(), 1);
        assert_eq!(res[0].main_module, "demo.exe");
        assert_eq!(res[0].builds[0].pdb_guid.as_deref(), Some("00112233445566778899AABBCCDDEEFF"));
        assert_eq!(res[0].builds[0].sha256.as_deref(), Some("abcdef"));
        let _ = fs::remove_dir_all(&tmp);
    }
}
