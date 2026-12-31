export interface AppConfig {
  repo_dir: string;
  selected_profile: string;
  game_dir: string;
  dxbc_dir: string;
  python_exe: string;
  metal_bin: string;
  memory_model: string;
}

export interface BuildEntry {
  module: string;
  pdb_guid?: string | null;
  pdb_age?: number | null;
  file_version?: string | null;
  timestamp?: number | null;
  size?: number | null;
  sha256?: string | null;
}

export interface IpaInfo {
  name: string;
  path: string;
  size: number;
}

export interface ProfileArtifacts {
  out_dir: string;
  has_catalog: boolean;
  has_lift: boolean;
  dxbc_count: number;
  has_shader_pack: boolean;
  shader_pack_size: number;
  ipa_files: IpaInfo[];
  data_packs: IpaInfo[];
}

export interface ProfileSummary {
  id: string;
  name: string;
  guest: string;
  main_module: string;
  aot_modules: string[];
  rom_dir: string;
  memory_model: string;
  fp_plain: boolean;
  has_build_py: boolean;
  builds: BuildEntry[];
  artifacts: ProfileArtifacts;
}

export interface CheckItem {
  id: string;
  label: string;
  status: "ok" | "error";
  hint: string;
}

export interface ProgramCheck {
  ok: boolean;
  id: string;
  name: string;
  exe: string;
  dir: string;
  checks: { id: string; label: string; status: "ok" | "warn" | "error"; detail: string }[];
}

export interface LogEvent {
  line: string;
  level: "info" | "stdout" | "stderr" | "error" | "ok";
}

export interface StageEvent {
  stage: string;
  status: "running" | "done" | "error" | "cancelled";
  message: string;
}

export type StageKey = "catalog" | "lift" | "dump" | "shaders" | "ios" | "import" | "pack" | "all";
