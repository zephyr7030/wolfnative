import { useEffect, useMemo, useRef, useState } from "react";
import { open } from "@tauri-apps/plugin-dialog";
import { revealItemInDir } from "@tauri-apps/plugin-opener";
import Watermark from "./Watermark";
import {
  addProgram,
  cancelBuild,
  getConfig,
  listProfiles,
  onBuildLog,
  onBuildStage,
  prepareComponents,
  runBuildStage,
  runDoctor,
  setConfig,
} from "./api";
import type {
  AppConfig,
  CheckItem,
  LogEvent,
  ProfileSummary,
  ProgramCheck,
  StageKey,
} from "./types";

const EMPTY_CFG: AppConfig = {
  repo_dir: "",
  selected_profile: "",
  game_dir: "",
  dxbc_dir: "",
  python_exe: "",
  metal_bin: "",
  memory_model: "tso",
};

function fmtSize(bytes: number): string {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const STAGE_LABEL: Record<string, string> = {
  catalog: "分析函数",
  lift: "转换代码",
  dump: "导出着色器",
  shaders: "转换着色器",
  ios: "打包 IPA",
  import: "导入游戏数据",
  pack: "导出资源包",
};

export default function App() {
  const [cfg, setCfg] = useState<AppConfig>(EMPTY_CFG);
  const [profiles, setProfiles] = useState<ProfileSummary[]>([]);
  const [checks, setChecks] = useState<CheckItem[]>([]);
  const [doctorBusy, setDoctorBusy] = useState(false);
  const [preparing, setPreparing] = useState(true);
  const [program, setProgram] = useState<ProgramCheck | null>(null);
  const [checking, setChecking] = useState(false);
  const [logs, setLogs] = useState<LogEvent[]>([]);
  const [logOpen, setLogOpen] = useState(false);
  const [advOpen, setAdvOpen] = useState(false);
  const [runningStage, setRunningStage] = useState<string | null>(null);
  const [statusText, setStatusText] = useState("");
  const [notice, setNotice] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const logBoxRef = useRef<HTMLDivElement>(null);
  const cfgRef = useRef<AppConfig>(cfg);
  cfgRef.current = cfg;

  const selectedProfile = useMemo(
    () => profiles.find((p) => p.id === cfg.selected_profile) ?? profiles[0] ?? null,
    [profiles, cfg.selected_profile],
  );

  // 组件全部内置，只在不完整时提示
  const missing = useMemo(() => checks.filter((c) => c.status === "error"), [checks]);

  const canBuild =
    !runningStage &&
    !doctorBusy &&
    !checking &&
    program?.ok !== false &&
    checks.length > 0 &&
    missing.length === 0 &&
    Boolean(selectedProfile) &&
    Boolean(cfg.game_dir.trim());

  const flash = (kind: "ok" | "err", text: string) => {
    setNotice({ kind, text });
    window.setTimeout(() => setNotice((prev) => (prev?.text === text ? null : prev)), 4000);
  };

  const refreshProfiles = async (repoDir: string, preferred?: string) => {
    if (!repoDir.trim()) {
      setProfiles([]);
      return;
    }
    try {
      const list = await listProfiles(repoDir);
      setProfiles(list);
      if (list.length > 0 && !list.some((p) => p.id === (preferred ?? cfgRef.current.selected_profile))) {
        const next = { ...cfgRef.current, repo_dir: repoDir, selected_profile: list[0].id };
        setCfg(next);
        await setConfig(next);
      }
    } catch (e) {
      setProfiles([]);
      flash("err", String(e));
    }
  };

  const checkEnv = async (targetCfg?: AppConfig) => {
    const c = targetCfg ?? cfgRef.current;
    setDoctorBusy(true);
    try {
      const res = await runDoctor(c);
      setChecks(res);
    } catch (e) {
      flash("err", String(e));
    } finally {
      setDoctorBusy(false);
    }
  };

  useEffect(() => {
    (async () => {
      try {
        await prepareComponents();
      } catch (e) {
        flash("err", String(e));
        return;
      } finally {
        setPreparing(false);
      }
      const loaded = await getConfig();
      setCfg(loaded);
      await Promise.all([
        loaded.repo_dir ? refreshProfiles(loaded.repo_dir, loaded.selected_profile) : Promise.resolve(),
        checkEnv(loaded),
      ]);
    })();
  }, []);

  useEffect(() => {
    let unLog: (() => void) | null = null;
    let unStage: (() => void) | null = null;
    (async () => {
      unLog = await onBuildLog((ev) => {
        if (ev.line.startsWith("[import] ")) setStatusText(ev.line.slice(9));
        if (ev.line.startsWith("[pack] ")) setStatusText(`导出资源包 ${ev.line.slice(7)}`);
        const dumped = /^\[dump\] (\d+) shaders, /.exec(ev.line);
        if (dumped) setStatusText(`导出着色器（${dumped[1]}）`);
        setLogs((prev) => (prev.length > 4000 ? [...prev.slice(-3500), ev] : [...prev, ev]));
      });
      unStage = await onBuildStage((ev) => {
        if (ev.stage === "pipeline") {
          setRunningStage(null);
          setStatusText("");
          if (ev.status === "done") {
            flash("ok", ev.message);
            void refreshProfiles(cfgRef.current.repo_dir);
          }
          return;
        }
        if (ev.status === "running") {
          setRunningStage(ev.stage);
          setStatusText(STAGE_LABEL[ev.stage] ?? ev.stage);
        } else {
          setRunningStage((cur) => (cur === ev.stage ? null : cur));
          if (ev.status === "done") {
            void refreshProfiles(cfgRef.current.repo_dir);
            setStatusText("");
          } else if (ev.status === "error") {
            setLogOpen(true);
            setStatusText(ev.message);
            flash("err", ev.message);
          } else {
            setStatusText("");
          }
        }
      });
    })();
    return () => {
      unLog?.();
      unStage?.();
    };
  }, []);

  useEffect(() => {
    if (logOpen && logBoxRef.current) {
      logBoxRef.current.scrollTop = logBoxRef.current.scrollHeight;
    }
  }, [logs, logOpen]);

  const persistCfg = async (next: AppConfig) => {
    setCfg(next);
    await setConfig(next);
  };

  const pickDir = async (title: string): Promise<string | null> => {
    const res = await open({ directory: true, multiple: false, title });
    return typeof res === "string" ? res : null;
  };

  // 选择程序：检查能否移植，可以时生成配置并选中
  const handlePick = async () => {
    const exe = await open({ multiple: false, title: "选择游戏程序", filters: [{ name: "Windows 程序", extensions: ["exe"] }] });
    if (typeof exe !== "string") return;
    setChecking(true);
    setProgram(null);
    try {
      const res = await addProgram(cfg, exe);
      setProgram(res);
      if (res.ok) {
        await persistCfg({ ...cfg, selected_profile: res.id, game_dir: res.dir });
        await refreshProfiles(cfg.repo_dir, res.id);
      }
    } catch (e) {
      flash("err", String(e));
    } finally {
      setChecking(false);
    }
  };

  const handleRun = async (stage: StageKey) => {
    if (!selectedProfile) return;
    try {
      await setConfig(cfg);
      setLogOpen(true);
      setRunningStage(stage === "all" ? "catalog" : stage);
      await runBuildStage(stage, selectedProfile.id, cfg);
    } catch (e) {
      setRunningStage(null);
      flash("err", String(e));
    }
  };

  const disabledReason = useMemo(() => {
    if (runningStage || doctorBusy || checking) return "";
    if (checks.length === 0) return "检测环境中";
    if (missing.length > 0) return "组件不完整";
    if (program?.ok === false) return "此程序不受支持";
    if (!selectedProfile || !cfg.game_dir.trim()) return "请选择游戏程序";
    return "";
  }, [runningStage, doctorBusy, checks.length, missing, selectedProfile, cfg.game_dir, checking, program]);

  const ipas = selectedProfile?.artifacts.ipa_files ?? [];
  const packs = selectedProfile?.artifacts.data_packs ?? [];

  return (
    <div className="page">
      <Watermark />
      {/* 顶栏 */}
      <header className="header">
        <div className="brand">
          <svg className="brand-mark" viewBox="0 0 64 64" fill="none">
            <rect x="4" y="4" width="56" height="56" rx="14" fill="#121721" stroke="#38bdf8" strokeWidth="2.5" />
            <path d="M14 46L23 19L32 34L41 19L50 46H41.5L39 32L32 43.5L25 32L22.5 46H14Z" fill="#38bdf8" />
          </svg>
          <span className="brand-name">WolfNative</span>
        </div>

        <div className="header-right">
          {profiles.length > 1 && (
            <select
              className="select"
              style={{ width: 130 }}
              value={selectedProfile?.id ?? ""}
              onChange={async (e) => {
                const p = profiles.find((x) => x.id === e.target.value);
                setProgram(null);
                await persistCfg({ ...cfg, selected_profile: e.target.value, game_dir: p?.rom_dir || cfg.game_dir });
              }}
            >
              {profiles.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          )}
          <button className="btn ghost" onClick={() => setAdvOpen((v) => !v)}>
            {advOpen ? "收起高级" : "高级"}
          </button>
        </div>
      </header>

      {notice && <div className={`notice ${notice.kind}`}>{notice.text}</div>}

      {/* 组件：准备期间与不完整时才显示 */}
      {preparing && (
        <div className="env-ok-bar" style={{ color: "var(--muted)", background: "var(--card)", borderColor: "var(--border)" }}>
          <span className="row"><span className="spinner" />正在准备组件</span>
        </div>
      )}
      {missing.length > 0 && (
        <section className="card">
          <div className="card-head">
            <span>组件不完整</span>
            <button className="btn sm" onClick={() => void checkEnv()} disabled={doctorBusy}>
              {doctorBusy ? "检测中" : "重检"}
            </button>
          </div>
          {missing.map((item) => (
            <div className="env-row" key={item.id}>
              <span className={`dot ${item.status}`} />
              <div>
                <div className="env-label">{item.label}</div>
                <div className="env-sub">{item.hint}</div>
              </div>
            </div>
          ))}
        </section>
      )}

      {/* 核心输入 */}
      <section className="card card-pad">
        <div className="field-row">
          <label className="label">游戏程序</label>
          <input
            className="input mono"
            readOnly
            placeholder="选择游戏的 .exe 文件"
            value={program?.ok === false ? program.exe : selectedProfile && cfg.game_dir ? `${cfg.game_dir}${cfg.game_dir.includes("\\") ? "\\" : "/"}${selectedProfile.main_module}` : ""}
          />
          <button className="btn" disabled={checking || !!runningStage || preparing} onClick={() => void handlePick()}>
            {checking ? "检查中" : "选择"}
          </button>
        </div>
      </section>

      {/* 检查结果：只列需要注意的项 */}
      {program && (
        <section className="card">
          <div className="card-head">
            <span>{program.name}</span>
            <span className={`pill ${program.ok ? "ok" : "err"}`}>{program.ok ? "可以构建" : "不支持"}</span>
          </div>
          {program.checks
            .filter((c) => c.status !== "ok")
            .map((c) => (
              <div className="env-row" key={c.id}>
                <span className={`dot ${c.status}`} />
                <div>
                  <div className="env-label">{c.label}</div>
                  <div className="env-sub">{c.detail}</div>
                </div>
              </div>
            ))}
        </section>
      )}

      {/* 主操作与产物 */}
      <section className="card">
        <div className="action-bar">
          <div className="progress-meta">
            {runningStage ? (
              <>
                <span className="spinner" />
                <span>{statusText || "构建中"}</span>
              </>
            ) : (
              <span>{disabledReason || (ipas.length > 0 ? "可重新构建" : "准备就绪")}</span>
            )}
          </div>
          {runningStage ? (
            <button className="btn danger lg" onClick={() => void cancelBuild()}>
              停止
            </button>
          ) : (
            <button className="btn primary lg" disabled={!canBuild} onClick={() => void handleRun("all")}>
              构建 IPA
            </button>
          )}
        </div>
        {ipas.map((ipa) => (
          <div className="ipa-row" key={ipa.path}>
            <div>
              <span className="mono" style={{ fontWeight: 600 }}>{ipa.name}</span>
              <span className="dim" style={{ marginLeft: 10 }}>{fmtSize(ipa.size)} · 未签名 · 未验证能否运行</span>
            </div>
            <button className="btn sm" onClick={() => void revealItemInDir(ipa.path).catch((e) => flash("err", String(e)))}>
              定位
            </button>
          </div>
        ))}
        {ipas.length > 0 && (
          <div className="ipa-row">
            <div>
              <span style={{ fontWeight: 600 }}>游戏数据</span>
              <span className="dim" style={{ marginLeft: 10 }}>安装 IPA 后，用 USB 导入，或将资源包放入应用文件夹</span>
            </div>
            <div className="row">
              <button className="btn sm" disabled={!!runningStage || !cfg.game_dir.trim()} onClick={() => void handleRun("pack")}>
                导出资源包
              </button>
              <button className="btn sm" disabled={!!runningStage || !cfg.game_dir.trim()} onClick={() => void handleRun("import")}>
                导入
              </button>
            </div>
          </div>
        )}
        {packs.map((p) => (
          <div className="ipa-row" key={p.path}>
            <div>
              <span className="mono" style={{ fontWeight: 600 }}>{p.name}</span>
              <span className="dim" style={{ marginLeft: 10 }}>{fmtSize(p.size)} · 资源包</span>
            </div>
            <button className="btn sm" onClick={() => void revealItemInDir(p.path).catch((e) => flash("err", String(e)))}>
              定位
            </button>
          </div>
        ))}
      </section>

      {/* 日志：默认收起，构建或出错时自动展开 */}
      {(logs.length > 0 || runningStage || logOpen) && (
        <details className="disclosure" open={logOpen} onToggle={(e) => setLogOpen((e.target as HTMLDetailsElement).open)}>
          <summary>
            <span>日志</span>
          </summary>
          <div className="disclosure-body" style={{ padding: 0, gap: 0 }}>
            <div className="row between" style={{ padding: "7px 12px", borderBottom: "1px solid var(--border)" }}>
              <span className="dim">{logs.length} 行</span>
              <div className="row">
                <button
                  className="btn sm"
                  disabled={logs.length === 0}
                  onClick={async () => {
                    await navigator.clipboard.writeText(logs.map((l) => l.line).join("\n"));
                    flash("ok", "已复制");
                  }}
                >
                  复制
                </button>
                <button className="btn sm" onClick={() => setLogs([])}>清空</button>
              </div>
            </div>
            <div className="log-box" ref={logBoxRef}>
              {logs.map((l, i) => (
                <div key={i} className={`log-line ${l.level}`}>
                  {l.line}
                </div>
              ))}
            </div>
          </div>
        </details>
      )}

      {/* 高级设置：按需展开 */}
      {advOpen && (
        <section className="card card-pad">
          <div className="field-row adv">
            <label className="label">着色器目录</label>
            <input
              className="input mono"
              placeholder="留空则自动导出"
              value={cfg.dxbc_dir}
              onChange={(e) => setCfg((p) => ({ ...p, dxbc_dir: e.target.value }))}
              onBlur={() => void setConfig(cfg)}
            />
            <button className="btn sm" onClick={async () => { const d = await pickDir("选择包含 *.dxbc 的目录"); if (d) await persistCfg({ ...cfg, dxbc_dir: d }); }}>浏览</button>

            <label className="label">Metal 工具</label>
            <input
              className="input mono"
              placeholder="可选，用于预编译着色器"
              value={cfg.metal_bin}
              onChange={(e) => setCfg((p) => ({ ...p, metal_bin: e.target.value }))}
              onBlur={() => void setConfig(cfg)}
            />
            <button className="btn sm" onClick={async () => { const d = await pickDir("选择 Metal Developer Tools 的 bin 目录"); if (d) await persistCfg({ ...cfg, metal_bin: d }); }}>浏览</button>
          </div>
          <div className="field-row two">
            <label className="label">内存模型</label>
            <select className="select" value={cfg.memory_model} onChange={(e) => void persistCfg({ ...cfg, memory_model: e.target.value })}>
              <option value="tso">tso（默认）</option>
              <option value="ordered">ordered（最严格，较慢）</option>
              <option value="relaxed">relaxed（最快，可能出错）</option>
            </select>
          </div>
        </section>
      )}
    </div>
  );
}
