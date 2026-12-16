/**
 * ComicLens Studio M4 审核台壳体：
 * 左侧系列 / 项目切换，顶部 3 卡点步骤条，内容区按卡点切换。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  Check,
  Circle,
  Clapperboard,
  Film,
  FolderPlus,
  Import,
  Lock,
  RefreshCw,
  ShieldCheck,
  Users,
} from "lucide-react";
import { ApiError, api } from "./api/client";
import CharacterRegistryModal from "./components/CharacterRegistryModal";
import CorpusIngestModal, {
  formatEpisodeRange,
  parseEpisodeRangeText,
} from "./components/CorpusIngestModal";
import Gate1PlanView from "./components/Gate1PlanView";
import Gate2ScriptReviewView from "./components/Gate2ScriptReviewView";
import Gate3ComplianceExportView from "./components/Gate3ComplianceExportView";
import type {
  CharacterRegistry,
  ComplianceStatusResponse,
  EpisodeInfo,
  IngestJob,
  ProjectSummary,
  SeriesSummary,
} from "./types/api";

export type GateId = "gate1" | "gate2" | "gate3";

interface GateMeta {
  id: GateId;
  index: string;
  title: string;
  hint: string;
}

const GATE_META: readonly GateMeta[] = [
  {
    id: "gate1",
    index: "卡点 #1",
    title: "选题与切片签核",
    hint: "AI 只出草案，由你拍板标题与高光切片",
  },
  {
    id: "gate2",
    index: "卡点 #2",
    title: "精选译文与双轨精校",
    hint: "只精校被选中的格子，其余语料自动跳过",
  },
  {
    id: "gate3",
    index: "卡点 #3",
    title: "合规门禁与成片导出",
    hint: "5 项硬指标红绿灯，草稿快审 / 终版门禁",
  },
];

function parseEpisodeList(raw: string): number[] | null {
  // 支持 1-5 / 1-3,5 / 1, 2, 3 三种写法。
  return parseEpisodeRangeText(raw);
}

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

function episodeIngestStatus(item: EpisodeInfo): "ready" | "partial" | "none" {
  if (item.ingest_status) return item.ingest_status;
  // 兼容旧后端：两阶段产物齐备才视为 ready，只有其一为 partial。
  if (item.vision_panel_count > 0 && item.total_panels > 0) return "ready";
  if (item.vision_panel_count > 0 || item.total_panels > 0 || item.ingested_stages.length > 0) {
    return "partial";
  }
  return "none";
}

export default function App() {
  const [seriesList, setSeriesList] = useState<SeriesSummary[]>([]);
  const [seriesLoading, setSeriesLoading] = useState(true);
  const [selectedSeriesId, setSelectedSeriesId] = useState<string>("");
  const [selectedProjectId, setSelectedProjectId] = useState<string>("");
  const [activeGate, setActiveGate] = useState<GateId>("gate1");
  const [banner, setBanner] = useState<string>("");

  const [planApproved, setPlanApproved] = useState<boolean>(false);
  const [hasScript, setHasScript] = useState<boolean>(false);
  const [compliance, setCompliance] = useState<ComplianceStatusResponse | null>(null);
  const [stateLoading, setStateLoading] = useState<boolean>(false);

  const [showNewProject, setShowNewProject] = useState<boolean>(false);
  const [newProjectId, setNewProjectId] = useState<string>("");
  const [newEpisodes, setNewEpisodes] = useState<string>("");
  const [creating, setCreating] = useState<boolean>(false);

  const [characterModalOpen, setCharacterModalOpen] = useState<boolean>(false);
  const [characterHint, setCharacterHint] = useState<number>(0);
  const [ingestModalOpen, setIngestModalOpen] = useState<boolean>(false);
  const [ingestMode, setIngestMode] = useState<"new" | "incremental">("new");
  const [seriesEpisodes, setSeriesEpisodes] = useState<EpisodeInfo[]>([]);
  const [newEpisodeTab, setNewEpisodeTab] = useState<"ready" | "all">("ready");
  const [activeIngest, setActiveIngest] = useState<IngestJob | null>(null);
  const [resumeIngestJobId, setResumeIngestJobId] = useState<string>("");

  const selectedSeries = useMemo(
    () => seriesList.find((item) => item.series_id === selectedSeriesId) ?? null,
    [seriesList, selectedSeriesId],
  );
  const selectedProject = useMemo(
    () =>
      selectedSeries?.projects.find((item) => item.project_id === selectedProjectId) ?? null,
    [selectedSeries, selectedProjectId],
  );
  const selectedEpisodeNumbers = useMemo(
    () => parseEpisodeRangeText(newEpisodes) ?? [],
    [newEpisodes],
  );
  const selectedSeriesReadyCount = useMemo(() => {
    if (selectedSeries?.ingested_count !== undefined) return selectedSeries.ingested_count;
    return selectedSeries?.ingested_episodes.length ?? 0;
  }, [selectedSeries]);
  const readyEpisodes = useMemo(
    () => seriesEpisodes.filter((item) => episodeIngestStatus(item) === "ready"),
    [seriesEpisodes],
  );
  const partialEpisodeCount = useMemo(
    () => seriesEpisodes.filter((item) => episodeIngestStatus(item) === "partial").length,
    [seriesEpisodes],
  );

  const loadSeries = useCallback(async (preferSeriesId?: string) => {
    setSeriesLoading(true);
    try {
      const list = await api.listSeries();
      setSeriesList(list);
      setSelectedSeriesId((current) => {
        const wanted = preferSeriesId || current;
        if (wanted && list.some((item) => item.series_id === wanted)) return wanted;
        return list[0]?.series_id ?? "";
      });
      setBanner("");
    } catch (error) {
      setBanner("加载系列列表失败：" + errorText(error));
    } finally {
      setSeriesLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadSeries();
  }, [loadSeries]);

  // 当前系列已入库话次：用于新建项目输入框下方的快捷 chips 与增量入库的来源 URL 预填。
  useEffect(() => {
    if (!selectedSeriesId) {
      setSeriesEpisodes([]);
      setActiveIngest(null);
      return;
    }
    let cancelled = false;
    void api
      .listEpisodes(selectedSeriesId)
      .then((data) => {
        if (!cancelled) {
          setSeriesEpisodes(data.episodes);
          if ((data.ready_count ?? 0) === 0 && data.episodes.length > 0) setNewEpisodeTab("all");
        }
      })
      .catch(() => {
        if (!cancelled) setSeriesEpisodes([]);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedSeriesId]);

  // 当前漫画角色表的新角色提示数（后端未升级时静默忽略）。
  useEffect(() => {
    if (!selectedSeriesId) {
      setCharacterHint(0);
      return;
    }
    let cancelled = false;
    void api
      .getCharacters(selectedSeriesId)
      .then((registry: CharacterRegistry) => {
        if (!cancelled) setCharacterHint(registry.unregistered_count ?? 0);
      })
      .catch(() => {
        if (!cancelled) setCharacterHint(0);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedSeriesId, characterModalOpen]);

  // 后台入库任务续接提示：有活跃任务时展示在系列卡片下方。
  useEffect(() => {
    if (!selectedSeriesId) {
      setActiveIngest(null);
      return;
    }
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    const poll = async () => {
      try {
        const data = await api.getActiveIngestJob(selectedSeriesId);
        if (!cancelled) setActiveIngest(data.active ? data.job : null);
      } catch (err) {
        if (!cancelled) setActiveIngest(null);
        // 后端尚未提供该端点（404/405）时停止无意义的轮询。
        if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
          stopped = true;
        }
      } finally {
        if (!cancelled && !stopped) timer = setTimeout(() => void poll(), 3000);
      }
    };
    void poll();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [selectedSeriesId, ingestModalOpen]);

  // 上一轮入库完成后，自动刷新系列与话次进度。
  useEffect(() => {
    if (!activeIngest) return;
    if (activeIngest.status === "queued" || activeIngest.status === "running") return;
    setActiveIngest(null);
    void loadSeries(selectedSeriesId);
  }, [activeIngest, loadSeries, selectedSeriesId]);

  useEffect(() => {
    if (!selectedSeries) {
      setSelectedProjectId("");
      return;
    }
    setSelectedProjectId((current) => {
      if (current && selectedSeries.projects.some((item) => item.project_id === current)) {
        return current;
      }
      return selectedSeries.projects[0]?.project_id ?? "";
    });
    if (!newEpisodes && selectedSeries.ingested_episodes.length > 0) {
      setNewEpisodes(selectedSeries.ingested_episodes.join(","));
    }
  }, [selectedSeries?.series_id]);

  const refreshProjectState = useCallback(async (seriesId: string, projectId: string) => {
    if (!seriesId || !projectId) {
      setPlanApproved(false);
      setHasScript(false);
      setCompliance(null);
      return;
    }
    setStateLoading(true);
    try {
      const [planRes, scriptRes, complianceRes] = await Promise.allSettled([
        api.getPlan(seriesId, projectId),
        api.getScript(seriesId, projectId),
        api.getCompliance(seriesId, projectId),
      ]);
      setPlanApproved(
        planRes.status === "fulfilled" ? planRes.value.editorial_plan.approved : false,
      );
      setHasScript(scriptRes.status === "fulfilled");
      setCompliance(complianceRes.status === "fulfilled" ? complianceRes.value : null);
    } finally {
      setStateLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshProjectState(selectedSeriesId, selectedProjectId);
  }, [refreshProjectState, selectedSeriesId, selectedProjectId]);

  // 仅在「已签核 → 撤销签核」或项目切换时回落到卡点 #1，避免签核后导航竞态被重置。
  const prevApprovedRef = useRef<boolean | null>(null);
  useEffect(() => {
    const wasApproved = prevApprovedRef.current;
    prevApprovedRef.current = planApproved;
    if (wasApproved === true && !planApproved && activeGate !== "gate1") {
      setActiveGate("gate1");
    }
  }, [activeGate, planApproved]);

  const handleRefresh = useCallback(async () => {
    await loadSeries(selectedSeriesId);
    await refreshProjectState(selectedSeriesId, selectedProjectId);
  }, [loadSeries, refreshProjectState, selectedSeriesId, selectedProjectId]);

  const toggleNewEpisode = useCallback((episodeNo: number) => {
    setNewEpisodes((current) => {
      const selected = new Set(parseEpisodeRangeText(current) ?? []);
      if (selected.has(episodeNo)) selected.delete(episodeNo);
      else selected.add(episodeNo);
      return formatEpisodeRange([...selected]);
    });
  }, []);

  const handleCreateProject = useCallback(async () => {
    if (!selectedSeriesId) return;
    const projectId = newProjectId.trim();
    const episodes = parseEpisodeList(newEpisodes);
    if (!projectId) {
      setBanner("请填写项目 ID（如 p_001）");
      return;
    }
    if (!episodes) {
      setBanner("话次列表格式非法，请填写升序正整数，如 1,2,3");
      return;
    }
    setCreating(true);
    try {
      await api.createProject(selectedSeriesId, {
        project_id: projectId,
        source_episodes: episodes,
        mode: "deep_commentary",
      });
      setNewProjectId("");
      setShowNewProject(false);
      setBanner("");
      await loadSeries(selectedSeriesId);
      setSelectedProjectId(projectId);
      setActiveGate("gate1");
    } catch (error) {
      setBanner("创建项目失败：" + errorText(error));
    } finally {
      setCreating(false);
    }
  }, [loadSeries, newEpisodes, newProjectId, selectedSeriesId]);

  // ---- 卡点状态推导 ----
  const gate1Done = planApproved;
  const gate2Locked = !gate1Done;
  const greenCount = compliance
    ? compliance.compliance_report.metrics.filter((metric) => metric.passed).length
    : null;
  const totalMetrics = compliance?.compliance_report.metrics.length ?? 5;

  const summary: ProjectSummary | null = selectedProject;

  return (
    <div className="flex h-full min-h-screen bg-console-bg text-console-ink">
      {/* 左侧栏 */}
      <aside className="flex w-64 shrink-0 flex-col border-r border-console-line bg-[#0d1320]">
        <div className="flex items-center gap-2 px-4 py-4">
          <Film className="h-5 w-5 text-indigo-400" />
          <div>
            <div className="text-sm font-semibold tracking-wide">ComicLens Studio</div>
            <div className="text-[11px] text-console-muted">深度漫评 · 16:9 工作台</div>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto px-3 pb-4">
          <button
            type="button"
            className="mb-3 flex w-full items-center justify-center gap-2 rounded-md bg-indigo-500 px-3 py-2 text-sm font-medium text-white shadow-sm shadow-indigo-900/40 transition hover:bg-indigo-400"
            onClick={() => {
              setIngestMode("new");
              setIngestModalOpen(true);
            }}
          >
            <Import className="h-4 w-4" />
            导入漫画
          </button>

          <div className="mb-1 flex items-center justify-between px-1">
            <span className="text-xs font-medium text-console-muted">系列</span>
            <button
              type="button"
              className="rounded p-1 text-console-muted hover:bg-white/5 hover:text-white"
              title="刷新工作区"
              onClick={() => void handleRefresh()}
            >
              <RefreshCw className={"h-3.5 w-3.5 " + (seriesLoading ? "animate-spin" : "")} />
            </button>
          </div>
          {seriesLoading && seriesList.length === 0 && (
            <div className="px-2 py-1 text-xs text-console-muted">加载中…</div>
          )}
          <div className="space-y-1">
            {seriesList.map((series) => (
              <button
                key={series.series_id}
                type="button"
                onClick={() => {
                  setSelectedSeriesId(series.series_id);
                  setSelectedProjectId("");
                  setNewEpisodes(series.ingested_episodes.join(","));
                }}
                className={
                  "w-full rounded-md px-2 py-2 text-left text-sm transition " +
                  (series.series_id === selectedSeriesId
                    ? "bg-indigo-500/20 text-white ring-1 ring-indigo-500/50"
                    : "text-slate-300 hover:bg-white/5")
                }
              >
                <div className="truncate font-medium">{series.series_title || series.series_id}</div>
                <div className="text-[11px] text-console-muted">
                  {series.series_id} · 已入库{" "}
                  {(series.ingested_count ?? series.ingested_episodes.length) > 0 ? (
                    <span className="font-semibold text-emerald-400">
                      {series.ingested_count ?? series.ingested_episodes.length}
                    </span>
                  ) : (
                    <span>0</span>
                  )}{" "}
                  / {series.episode_count} 话
                </div>
              </button>
            ))}
          </div>

          {selectedSeries && (
            <div className="mt-2 space-y-1.5">
              <button
                type="button"
                className="flex w-full items-center justify-center gap-1.5 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-2 py-1.5 text-[11px] text-emerald-200 hover:bg-emerald-500/20"
                onClick={() => {
                  setIngestMode("incremental");
                  setIngestModalOpen(true);
                }}
              >
                <Import className="h-3.5 w-3.5" />
                为「{selectedSeries.series_title || selectedSeries.series_id}」增量入库新话次
              </button>
              <button
                type="button"
                disabled={!selectedSeriesId}
                className="flex w-full items-center justify-center gap-1.5 rounded-md border border-console-line px-2 py-1.5 text-[11px] text-slate-200 hover:bg-white/5 disabled:opacity-40"
                onClick={() => setCharacterModalOpen(true)}
              >
                <Users className="h-3.5 w-3.5" />
                <span className="truncate">
                  「{selectedSeries.series_title || selectedSeries.series_id}」角色与配音
                </span>
                {characterHint > 0 && (
                  <span className="shrink-0 rounded bg-amber-500/20 px-1 text-[10px] text-amber-200">
                    +{characterHint} 新角色
                  </span>
                )}
              </button>
              {activeIngest && (
                <button
                  type="button"
                  className="flex w-full items-start gap-1.5 rounded-md border border-sky-500/40 bg-sky-500/10 px-2 py-1.5 text-left text-[10px] text-sky-200 hover:bg-sky-500/20"
                  title="点击查看实时进度"
                  onClick={() => {
                    setResumeIngestJobId(activeIngest.job_id);
                    setIngestMode("incremental");
                    setIngestModalOpen(true);
                  }}
                >
                  <span className="mt-1 h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-sky-400" />
                  <span className="min-w-0 flex-1">
                    <span className="block font-medium">
                      正在入库（{activeIngest.progress}%）
                    </span>
                    <span className="line-clamp-2 text-sky-300/80">
                      {(activeIngest.stage_detail || activeIngest.message || "处理中") +
                        " · 点击查看"}
                    </span>
                  </span>
                </button>
              )}
            </div>
          )}

          {selectedSeries && (
            <>
              <div className="mb-1 mt-4 flex items-center justify-between px-1">
                <span className="text-xs font-medium text-console-muted">项目</span>
                <button
                  type="button"
                  className="flex items-center gap-1 rounded px-1.5 py-1 text-[11px] text-console-muted hover:bg-white/5 hover:text-white"
                  onClick={() => setShowNewProject((v) => !v)}
                >
                  <FolderPlus className="h-3.5 w-3.5" />
                  新建
                </button>
              </div>

              {showNewProject && (
                <div className="mb-2 space-y-2 rounded-md border border-console-line bg-console-panel p-2">
                  <input
                    className="console-input w-full"
                    placeholder="项目 ID，如 p_001"
                    value={newProjectId}
                    onChange={(event) => setNewProjectId(event.target.value)}
                  />
                  <input
                    className="console-input w-full"
                    placeholder="话次，如 1-5 或 1,2,3"
                    value={newEpisodes}
                    onChange={(event) => setNewEpisodes(event.target.value)}
                  />
                  {seriesEpisodes.length > 0 && (
                    <>
                      <div className="flex items-center gap-1 text-[10px]">
                        <button
                          type="button"
                          className={
                            "flex-1 rounded px-1.5 py-1 transition " +
                            (newEpisodeTab === "ready"
                              ? "bg-emerald-500/20 text-emerald-200"
                              : "text-console-muted hover:bg-white/5")
                          }
                          onClick={() => setNewEpisodeTab("ready")}
                        >
                          已入库 ({selectedSeriesReadyCount})
                        </button>
                        <button
                          type="button"
                          className={
                            "flex-1 rounded px-1.5 py-1 transition " +
                            (newEpisodeTab === "all"
                              ? "bg-indigo-500/25 text-white"
                              : "text-console-muted hover:bg-white/5")
                          }
                          onClick={() => setNewEpisodeTab("all")}
                        >
                          全部 ({selectedSeries?.episode_count ?? seriesEpisodes.length})
                        </button>
                      </div>
                      {partialEpisodeCount > 0 && (
                        <div className="text-[10px] text-amber-300/80">
                          {partialEpisodeCount} 话仅部分入库（琥珀色 · 未完），请先补全再选入项目
                        </div>
                      )}
                      <div className="flex max-h-44 flex-wrap content-start gap-1 overflow-y-auto rounded border border-console-line/60 bg-black/20 p-1">
                        {(newEpisodeTab === "ready"
                          ? readyEpisodes
                          : seriesEpisodes
                        ).map((item) => {
                          const status = episodeIngestStatus(item);
                          const selected = selectedEpisodeNumbers.includes(item.episode_no);
                          const projects = item.used_by_projects ?? [];
                          const disabled = status !== "ready";
                          const tooltip =
                            `第 ${item.episode_no} 话${item.title ? " · " + item.title : ""}` +
                            (status === "partial"
                              ? " · 仅完成部分步骤，请先增量入库补全"
                              : status === "none"
                                ? " · 尚未入库，请先增量入库"
                                : selected
                                  ? " · 点击取消选中"
                                  : " · 点击选入项目") +
                            (projects.length > 0 ? ` · 已被项目 ${projects.join(", ")} 使用` : "");
                          return (
                            <button
                              key={item.episode_no}
                              type="button"
                              disabled={disabled}
                              title={tooltip}
                              aria-pressed={selected}
                              className={
                                "relative flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] transition " +
                                (status === "ready"
                                  ? selected
                                    ? "bg-indigo-500/80 text-white ring-1 ring-indigo-300"
                                    : "border border-emerald-500/50 bg-emerald-500/15 text-emerald-200 hover:bg-indigo-500/25 hover:text-white"
                                  : status === "partial"
                                    ? "cursor-not-allowed border border-dashed border-amber-500/60 bg-amber-500/10 text-amber-300/80"
                                    : "cursor-not-allowed bg-white/[0.03] text-slate-600")
                              }
                              onClick={() => {
                                if (status === "ready") toggleNewEpisode(item.episode_no);
                              }}
                            >
                              第{item.episode_no}话
                              {status === "ready" ? " ✓" : status === "partial" ? " · 未完" : ""}
                              {projects.length > 0 && (
                                <span className="h-1.5 w-1.5 rounded-full bg-sky-400" />
                              )}
                            </button>
                          );
                        })}
                      </div>
                      <div className="flex items-center gap-2 text-[10px]">
                        <button
                          type="button"
                          className="text-emerald-300 hover:text-emerald-100 disabled:opacity-40"
                          disabled={readyEpisodes.length === 0}
                          onClick={() =>
                            setNewEpisodes(
                              formatEpisodeRange(readyEpisodes.map((item) => item.episode_no)),
                            )
                          }
                        >
                          全选已入库
                        </button>
                        <button
                          type="button"
                          className="text-console-muted hover:text-white"
                          onClick={() => setNewEpisodes("")}
                        >
                          清空
                        </button>
                        <span className="ml-auto text-console-muted">
                          已选 {selectedEpisodeNumbers.length} 话
                        </span>
                      </div>
                    </>
                  )}
                  <button
                    type="button"
                    disabled={creating}
                    className="w-full rounded-md bg-indigo-500 px-2 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
                    onClick={() => void handleCreateProject()}
                  >
                    {creating ? "创建中…" : "创建项目"}
                  </button>
                </div>
              )}

              <div className="space-y-1">
                {selectedSeries.projects.length === 0 && (
                  <div className="px-2 py-1 text-xs text-console-muted">暂无项目</div>
                )}
                {selectedSeries.projects.map((project) => (
                  <button
                    key={project.project_id}
                    type="button"
                    onClick={() => {
                      setSelectedProjectId(project.project_id);
                      setActiveGate("gate1");
                    }}
                    className={
                      "flex w-full items-center justify-between rounded-md px-2 py-2 text-left text-sm transition " +
                      (project.project_id === selectedProjectId
                        ? "bg-white/10 text-white"
                        : "text-slate-300 hover:bg-white/5")
                    }
                  >
                    <span className="truncate">{project.project_id}</span>
                    <span className="ml-2 flex items-center gap-1 text-[10px] text-console-muted">
                      {project.has_final || project.has_draft ? (
                        <Clapperboard className="h-3.5 w-3.5 text-emerald-400" />
                      ) : null}
                      {project.plan_approved ? (
                        <Check className="h-3.5 w-3.5 text-emerald-400" />
                      ) : (
                        <Circle className="h-3 w-3 text-slate-500" />
                      )}
                    </span>
                  </button>
                ))}
              </div>
            </>
          )}
        </div>

      </aside>

      {/* 主区域 */}
      <main className="flex min-w-0 flex-1 flex-col">
        <header className="border-b border-console-line bg-[#0d1320] px-5 py-3">
          <div className="mb-2 flex items-center justify-between">
            <div className="text-sm text-console-muted">
              {selectedSeries ? (
                <>
                  <span className="text-console-ink">{selectedSeries.series_title || selectedSeries.series_id}</span>
                  <span className="mx-2">/</span>
                  <span>{selectedProjectId || "未选择项目"}</span>
                  {summary && (
                    <span className="ml-2 rounded bg-white/5 px-1.5 py-0.5 text-[11px]">
                      话次 {summary.source_episodes.join(", ")}
                    </span>
                  )}
                </>
              ) : (
                "请选择或导入一个系列"
              )}
            </div>
            <div className="flex items-center gap-2 text-[11px] text-console-muted">
              <ShieldCheck className="h-3.5 w-3.5" />
              {gate2Locked ? "先签核卡点 #1" : activeGate === "gate1" ? "卡点 #1" : activeGate === "gate2" ? "卡点 #2" : "卡点 #3"}
            </div>
          </div>

          {/* 顶部 3 卡点步骤条 */}
          <nav className="grid grid-cols-3 gap-2">
            {GATE_META.map((gate) => {
              const locked = gate.id === "gate2" && gate2Locked;
              const active = activeGate === gate.id;
              let status: ReactNode;
              if (gate.id === "gate1") {
                status = gate1Done ? (
                  <span className="flex items-center gap-1 text-emerald-400">
                    <Check className="h-3.5 w-3.5" /> 已签核
                  </span>
                ) : (
                  <span className="flex items-center gap-1 text-amber-400">
                    <Circle className="h-3 w-3" /> 待处理
                  </span>
                );
              } else if (gate.id === "gate2") {
                status = locked ? (
                  <span className="flex items-center gap-1 text-slate-500">
                    <Lock className="h-3.5 w-3.5" /> 先完成卡点 #1
                  </span>
                ) : hasScript ? (
                  <span className="flex items-center gap-1 text-emerald-400">
                    <Check className="h-3.5 w-3.5" /> 已生成
                  </span>
                ) : (
                  <span className="flex items-center gap-1 text-amber-400">
                    <Circle className="h-3 w-3" /> 待生成
                  </span>
                );
              } else if (greenCount === null) {
                status = <span className="text-slate-500">未评估</span>;
              } else if (compliance?.manual_override && !compliance.all_passed) {
                status = <span className="text-amber-400">红灯 · 人工放行</span>;
              } else if (compliance?.all_passed) {
                status = (
                  <span className="flex items-center gap-1 text-emerald-400">
                    <ShieldCheck className="h-3.5 w-3.5" /> {greenCount}/{totalMetrics} 通过
                  </span>
                );
              } else {
                status = (
                  <span className="flex items-center gap-1 text-red-400">
                    <Lock className="h-3.5 w-3.5" /> {greenCount}/{totalMetrics} 阻断
                  </span>
                );
              }

              return (
                <button
                  key={gate.id}
                  type="button"
                  disabled={locked}
                  onClick={() => setActiveGate(gate.id)}
                  className={
                    "rounded-lg border px-3 py-2 text-left transition " +
                    (active
                      ? "border-indigo-500/70 bg-indigo-500/15"
                      : "border-console-line bg-console-panel hover:border-slate-500/60 ") +
                    (locked ? " cursor-not-allowed opacity-50" : "")
                  }
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[11px] text-console-muted">{gate.index}</span>
                    <span className="text-[11px]">{status}</span>
                  </div>
                  <div className="mt-0.5 text-sm font-medium">{gate.title}</div>
                  <div className="hidden text-[11px] text-console-muted md:block">{gate.hint}</div>
                </button>
              );
            })}
          </nav>
        </header>

        {banner && (
          <div className="border-b border-red-500/30 bg-red-500/10 px-5 py-2 text-sm text-red-300">
            {banner}
          </div>
        )}

        <div className="flex-1 overflow-y-auto px-5 py-4">
          {!selectedSeriesId ? (
            <div className="console-panel mx-auto max-w-xl p-6">
              <h2 className="text-base font-semibold">导入你的第一部漫画</h2>
              <p className="mt-2 text-sm text-console-muted">
                全流程零命令行：粘贴作品目录 URL 或上传本话长图，系统会自动抓图、切分镜、识图并写入语料库。
              </p>
              <ol className="mt-4 space-y-2 text-sm text-console-muted">
                <li>1. 点击「导入漫画」，粘贴 WEBTOON / Naver 作品目录 URL 并解析目录；</li>
                <li>2. 或切换到「本地上传」，拖入 .zip 压缩包（按 ep_001/ 分话）或单话多张长图；</li>
                <li>3. 入库完成后一键用这些话次新建选题项目，进入 3 卡点审核流。</li>
              </ol>
              <button
                type="button"
                className="mt-4 flex items-center gap-2 rounded-md bg-indigo-500 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-400"
                onClick={() => {
                  setIngestMode("new");
                  setIngestModalOpen(true);
                }}
              >
                <Import className="h-4 w-4" />
                导入漫画
              </button>
            </div>
          ) : !selectedProjectId ? (
            <EmptyState text="当前系列还没有项目。点击左侧「新建」创建一个 deep_commentary 项目开始。" />
          ) : (
            <>
              {stateLoading && (
                <div className="mb-3 text-xs text-console-muted">正在同步项目状态…</div>
              )}
              <div key={`${selectedSeriesId}/${selectedProjectId}/${activeGate}`}>
                {activeGate === "gate1" && (
                  <Gate1PlanView
                    seriesId={selectedSeriesId}
                    projectId={selectedProjectId}
                    onChanged={() => void handleRefresh()}
                    onNavigateGate2={() => setActiveGate("gate2")}
                  />
                )}
                {activeGate === "gate2" && (
                  <Gate2ScriptReviewView
                    seriesId={selectedSeriesId}
                    projectId={selectedProjectId}
                    onChanged={() => void handleRefresh()}
                    onNavigateGate3={() => setActiveGate("gate3")}
                    onOpenCharacters={() => setCharacterModalOpen(true)}
                  />
                )}
                {activeGate === "gate3" && (
                  <Gate3ComplianceExportView
                    seriesId={selectedSeriesId}
                    projectId={selectedProjectId}
                    onChanged={() => void handleRefresh()}
                  />
                )}
              </div>
            </>
          )}
        </div>
      </main>

      <CharacterRegistryModal
        seriesId={selectedSeriesId}
        seriesTitle={selectedSeries?.series_title}
        open={characterModalOpen}
        onClose={() => setCharacterModalOpen(false)}
        onSaved={() => void loadSeries(selectedSeriesId)}
      />

      <CorpusIngestModal
        open={ingestModalOpen}
        initialMode={ingestMode}
        seriesId={selectedSeriesId || undefined}
        seriesTitle={selectedSeries?.series_title}
        sourceUrl={seriesEpisodes[0]?.source_url}
        resumeJobId={resumeIngestJobId || undefined}
        onClose={() => {
          setIngestModalOpen(false);
          setResumeIngestJobId("");
        }}
        onIngested={(seriesId) => {
          setActiveIngest(null);
          void loadSeries(seriesId);
        }}
        onCreateProject={(seriesId, episodes) => {
          setSelectedSeriesId(seriesId);
          setSelectedProjectId("");
          setNewEpisodes(formatEpisodeRange(episodes));
          setShowNewProject(true);
          setIngestModalOpen(false);
          void loadSeries(seriesId);
        }}
      />
    </div>
  );
}

function EmptyState({ text }: { text: string }) {
  return (
    <div className="console-panel flex min-h-[240px] items-center justify-center p-6 text-center text-sm text-console-muted">
      {text}
    </div>
  );
}
