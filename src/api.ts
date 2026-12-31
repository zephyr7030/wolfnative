import { invoke } from "@tauri-apps/api/core";
import { listen, UnlistenFn } from "@tauri-apps/api/event";
import type {
  AppConfig,
  CheckItem,
  LogEvent,
  ProfileSummary,
  ProgramCheck,
  StageEvent,
  StageKey,
} from "./types";

export const prepareComponents = () => invoke<void>("prepare_components");
export const getConfig = () => invoke<AppConfig>("get_config");
export const setConfig = (cfg: AppConfig) => invoke<void>("set_config", { cfg });
export const saveLogFile = (path: string, content: string) => invoke<void>("save_log_file", { path, content });
export const listProfiles = (repoDir: string) => invoke<ProfileSummary[]>("list_profiles", { repoDir });
export const runDoctor = (cfg: AppConfig) => invoke<CheckItem[]>("doctor_check", { cfg });
export const addProgram = (cfg: AppConfig, exe: string) => invoke<ProgramCheck>("add_program", { cfg, exe });
export const runBuildStage = (stage: StageKey, profileId: string, cfg: AppConfig) =>
  invoke<void>("run_build_stage", { req: { stage, profile_id: profileId, cfg } });
export const cancelBuild = () => invoke<void>("cancel_build");

export const onBuildLog = (cb: (ev: LogEvent) => void): Promise<UnlistenFn> =>
  listen<LogEvent>("build-log", (e) => cb(e.payload));

export const onBuildStage = (cb: (ev: StageEvent) => void): Promise<UnlistenFn> =>
  listen<StageEvent>("build-stage", (e) => cb(e.payload));
