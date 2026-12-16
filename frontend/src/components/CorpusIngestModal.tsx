/**
 * M4.5-T3：导入漫画与实时入库弹窗。
 *
 * 零命令行入库体验：
 *
 * * Tab 1「网址抓取」：粘贴目录 URL → 解析目录 → 选择话次范围 → 抓取并识图；
 * * Tab 2「本地上传」：ZIP 多话压缩包 或 单话多图 → 上传并自动切图识图；
 * * SSE 实时进度面板：总进度、各话状态徽章、有效格数、VLM 缓存命中 / 新请求。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  CloudDownload,
  FileArchive,
  FolderOpen,
  Loader2,
  Rocket,
  Upload,
  X,
  XCircle,
} from "lucide-react";
import { ApiError, api, subscribeIngestJobEvents } from "../api/client";
import type { CatalogPreview, EpisodeInfo, IngestEvent, IngestJob } from "../types/api";

export type CorpusIngestEntryMode = "new" | "incremental";

export interface CorpusIngestModalProps {
  open: boolean;
  /** 当前选中的系列；增量入库时用它预填 series_id 与来源 URL。 */
  seriesId?: string;
  seriesTitle?: string;
  sourceUrl?: string;
  /** 打开时的进入态；缺省按是否有 seriesId 判断。 */
  initialMode?: CorpusIngestEntryMode;
  /** 后台活跃任务续接：非空时打开弹窗后直接接回该任务的 SSE 流。 */
  resumeJobId?: string;
  onClose: () => void;
  /** 入库完成回调，用于刷新左侧作品列表。 */
  onIngested?: (seriesId: string, episodes: number[]) => void;
  /** 「立即新建选题项目」回调。 */
  onCreateProject?: (seriesId: string, episodes: number[]) => void;
}

type TabId = "url" | "upload";
type UploadKind = "zip" | "images";

interface EpisodeBadge {
  episode: number;
  status: "pending" | "running" | "succeeded" | "failed";
  stage: string;
}

interface EpisodeStageState {
  status: EpisodeBadge["status"];
  stage: string;
}

const STAGE_LABELS: Record<string, string> = {
  queued: "排队中",
  s1_crawl: "抓图",
  s2_segment: "切图",
  s3_vision: "识图",
  done: "完成",
};

const STAGE_BADGE: Record<string, string> = {
  queued: "bg-slate-600/40 text-slate-300",
  s1_crawl: "bg-sky-600/30 text-sky-200",
  s2_segment: "bg-amber-600/30 text-amber-200",
  s3_vision: "bg-violet-600/30 text-violet-200",
  done: "bg-emerald-600/30 text-emerald-200",
};

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

function existingStatus(item: EpisodeInfo): "ready" | "partial" | "none" {
  if (item.ingest_status) return item.ingest_status;
  if (item.vision_panel_count > 0 && item.total_panels > 0) return "ready";
  if (item.vision_panel_count > 0 || item.total_panels > 0 || item.ingested_stages.length > 0) {
    return "partial";
  }
  return "none";
}

function formatElapsed(ms: number | undefined): string {
  const totalSeconds = Math.max(0, Math.floor((ms ?? 0) / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

const INGEST_STEPS: ReadonlyArray<{ key: string; label: string }> = [
  { key: "s1_crawl", label: "1. 抓取原图" },
  { key: "s2_segment", label: "2. 切分镜" },
  { key: "s3_vision", label: "3. 视觉识图" },
];

/** 把话次列表压缩成 `1-5,8` 这样的可读写法。 */
export function formatEpisodeRange(numbers: number[]): string {
  if (numbers.length === 0) return "";
  const sorted = [...new Set(numbers)].sort((a, b) => a - b);
  const parts: string[] = [];
  let start = sorted[0];
  let prev = sorted[0];
  for (let i = 1; i <= sorted.length; i += 1) {
    const current = sorted[i];
    if (current !== prev + 1) {
      parts.push(start === prev ? `${start}` : `${start}-${prev}`);
      start = current;
    }
    prev = current;
  }
  return parts.join(",");
}

/** 解析 `1-5`、`1-3,5`、`1, 2, 3` 等写法；非法返回 null。 */
export function parseEpisodeRangeText(raw: string): number[] | null {
  const text = raw.trim();
  if (!text) return null;
  const chunks = text.split(/[,，\s]+/).filter(Boolean);
  const episodes: number[] = [];
  for (const chunk of chunks) {
    const range = /^(\d+)\s*[-~—至]\s*(\d+)$/.exec(chunk);
    if (range) {
      const from = Number(range[1]);
      const to = Number(range[2]);
      if (!Number.isInteger(from) || !Number.isInteger(to)) return null;
      if (from < 1 || to < 1) return null;
      const [lo, hi] = from <= to ? [from, to] : [to, from];
      if (hi - lo > 999) return null;
      for (let value = lo; value <= hi; value += 1) episodes.push(value);
      continue;
    }
    if (!/^\d+$/.test(chunk)) return null;
    const value = Number(chunk);
    if (!Number.isInteger(value) || value < 1) return null;
    episodes.push(value);
  }
  if (episodes.length === 0) return null;
  return [...new Set(episodes)].sort((a, b) => a - b);
}

export default function CorpusIngestModal({
  open,
  seriesId,
  seriesTitle,
  sourceUrl,
  initialMode,
  resumeJobId,
  onClose,
  onIngested,
  onCreateProject,
}: CorpusIngestModalProps) {
  const [entryMode, setEntryMode] = useState<CorpusIngestEntryMode>(
    seriesId ? "incremental" : "new",
  );
  const [tab, setTab] = useState<TabId>("url");
  const [urlValue, setUrlValue] = useState<string>(sourceUrl ?? "");
  const [seriesIdValue, setSeriesIdValue] = useState<string>(seriesId ?? "");
  const [seriesTitleValue, setSeriesTitleValue] = useState<string>(seriesTitle ?? "");
  const [preview, setPreview] = useState<CatalogPreview | null>(null);
  const [rangeText, setRangeText] = useState<string>("");
  const [uploadKind, setUploadKind] = useState<UploadKind>("zip");
  const [files, setFiles] = useState<File[]>([]);
  const [imageEpisodeNo, setImageEpisodeNo] = useState<string>("1");
  const [job, setJob] = useState<IngestJob | null>(null);
  const [episodeBadges, setEpisodeBadges] = useState<Record<number, EpisodeStageState>>({});
  const [busy, setBusy] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [notice, setNotice] = useState<string>("");
  const [dragOver, setDragOver] = useState<boolean>(false);
  const streamRef = useRef<AbortController | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const urlTouchedRef = useRef<boolean>(false);
  const snapshotTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const startStreamRef = useRef<((jobId: string) => void) | null>(null);
  const logsRef = useRef<HTMLDivElement | null>(null);
  /** 增量弹窗内的已有话次状态网格（来自 GET /api/series/{id}/episodes）。 */
  const [existingEpisodes, setExistingEpisodes] = useState<EpisodeInfo[]>([]);
  const [existingLoading, setExistingLoading] = useState<boolean>(false);
  const [existingFilter, setExistingFilter] = useState<"none" | "all" | "ready">("none");

  const wasOpenRef = useRef<boolean>(false);
  useEffect(() => {
    const justOpened = open && !wasOpenRef.current;
    wasOpenRef.current = open;
    if (!justOpened) return;
    setEntryMode(initialMode ?? (seriesId ? "incremental" : "new"));
    const startingIncremental = (initialMode ?? (seriesId ? "incremental" : "new")) === "incremental";
    setUrlValue(startingIncremental ? (sourceUrl ?? "") : "");
    setSeriesIdValue(startingIncremental ? (seriesId ?? "") : "");
    setSeriesTitleValue(startingIncremental ? (seriesTitle ?? "") : "");
    setPreview(null);
    setRangeText("");
    setFiles([]);
    // 后台仍有进行中的任务时保留，关闭再打开不丢进度。
    setJob((current) =>
      current && (current.status === "queued" || current.status === "running") ? current : null,
    );
    setEpisodeBadges({});
    setError("");
    setNotice("");
    urlTouchedRef.current = false;
  }, [open, seriesId, seriesTitle, sourceUrl, initialMode, resumeJobId]);

  // 后台活跃任务无缝续接：接回该 job 的快照与 SSE 流。
  useEffect(() => {
    if (!open) return;
    const jobId = resumeJobId?.trim();
    if (!jobId) return;
    if (job && job.job_id === jobId) return;
    resetJob();
    setNotice("已接回后台入库任务，继续显示实时进度…");
    void api
      .getIngestJob(jobId)
      .then((snapshot) => {
        setJob(snapshot);
        setSeriesIdValue((current) => current || snapshot.series_id);
        setSeriesTitleValue((current) => current || snapshot.series_title);
        if (snapshot.status === "queued" || snapshot.status === "running") {
          startStreamRef.current?.(snapshot.job_id);
        }
      })
      .catch((err) => setError("接回后台入库任务失败：" + errorText(err)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, resumeJobId]);

  // 增量模式：打开即拉取已有话次状态网格（未入库 / 全部 / 已入库）。
  useEffect(() => {
    if (!open || entryMode !== "incremental") {
      setExistingEpisodes([]);
      return;
    }
    const lookupId = (seriesId ?? seriesIdValue).trim();
    if (!lookupId) {
      setExistingEpisodes([]);
      return;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      setExistingLoading(true);
      void api
        .listEpisodes(lookupId)
        .then((data) => {
          if (cancelled) return;
          setExistingEpisodes(data.episodes);
          if ((data.ready_count ?? 0) === 0 && data.episodes.length > 0) setExistingFilter("all");
        })
        .catch(() => {
          if (!cancelled) setExistingEpisodes([]);
        })
        .finally(() => {
          if (!cancelled) setExistingLoading(false);
        });
    }, 350);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
    // seriesIdValue 仅在未传入 seriesId 时作为回退查询键。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, entryMode, seriesId, seriesIdValue, job?.status]);

  // 增量入库时异步补齐来源 URL（系列话次列表是异步拉取的），不覆盖用户已输入的内容。
  useEffect(() => {
    if (!open) return;
    if (entryMode !== "incremental") return;
    if (urlTouchedRef.current) return;
    if (!sourceUrl) return;
    setUrlValue((current) => (current ? current : sourceUrl));
  }, [open, sourceUrl, entryMode]);

  // 弹窗内切换到「增量入库」进入态时，用当前选中系列预填系列 ID。
  useEffect(() => {
    if (!open) return;
    if (entryMode !== "incremental") return;
    if (!seriesId) return;
    setSeriesIdValue((current) => (current ? current : seriesId));
    setSeriesTitleValue((current) => (current ? current : (seriesTitle ?? "")));
  }, [open, entryMode, seriesId, seriesTitle]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  useEffect(
    () => () => {
      streamRef.current?.abort();
      streamRef.current = null;
      if (snapshotTimerRef.current) clearTimeout(snapshotTimerRef.current);
    },
    [],
  );

  const resetJob = useCallback(() => {
    streamRef.current?.abort();
    streamRef.current = null;
    if (snapshotTimerRef.current) {
      clearTimeout(snapshotTimerRef.current);
      snapshotTimerRef.current = null;
    }
    setJob(null);
    setEpisodeBadges({});
  }, []);

  const handleEvent = useCallback(
    (event: IngestEvent) => {
      setEpisodeBadges((current) => {
        const next = { ...current };
        const episode = event.current_episode;
        if (episode > 0) {
          const previous = next[episode] ?? { status: "pending" as const, stage: "queued" };
          if (event.type === "episode_failed" || event.type === "failed") {
            next[episode] = { status: "failed", stage: previous.stage };
          } else if (event.type === "episode_finished") {
            next[episode] = { status: "succeeded", stage: "done" };
          } else if (event.type === "episode_started") {
            next[episode] = { status: "running", stage: "s1_crawl" };
          } else if (
            event.stage === "s1_crawl" ||
            event.stage === "s2_segment" ||
            event.stage === "s3_vision"
          ) {
            next[episode] = { status: "running", stage: event.stage };
          }
        }
        return next;
      });
      const episode = event.current_episode > 0 ? event.current_episode : 0;
      setJob((current) => {
        if (current && current.job_id !== event.job_id) return current;
        const base: IngestJob =
          current ??
          ({
            job_id: event.job_id,
            series_id: seriesIdValue,
            series_title: seriesTitleValue,
            mode: "remote",
            status: event.status,
            stage: event.stage,
            progress: event.progress,
            current_episode: event.current_episode,
            total_episodes: event.total_episodes ?? 0,
            succeeded_episodes: [],
            failed_episodes: [],
            episode_results: [],
            total_panels: 0,
            valid_panels: 0,
            cache_hits: 0,
            cache_misses: 0,
            vlm_calls: 0,
            error: "",
            message: event.message,
            vision_model: "",
            created_at: event.timestamp,
            updated_at: event.timestamp,
            started_at: event.timestamp,
            finished_at: "",
            events: [],
          } as IngestJob);
        const next: IngestJob = {
          ...base,
          status: event.status,
          stage: event.stage,
          progress: event.progress,
          message: event.message || base.message,
          current_episode: episode || base.current_episode,
          total_episodes: event.total_episodes ?? base.total_episodes,
          current_episode_index: event.current_episode_index ?? base.current_episode_index,
          completed_episodes: event.completed_episodes ?? base.completed_episodes,
          episode_progress: event.episode_progress ?? base.episode_progress,
          stage_detail: event.stage_detail ?? base.stage_detail,
          valid_panels: event.valid_panels ?? base.valid_panels,
          cache_hits: event.cache_hits ?? base.cache_hits,
          vlm_calls: event.vlm_calls ?? base.vlm_calls,
          elapsed_ms: event.elapsed_ms ?? base.elapsed_ms,
        };
        if (event.type === "episode_finished" && event.data) {
          const item = event.data;
          next.episode_results = [
            ...base.episode_results.filter((row) => row.episode_no !== item.episode_no),
            item,
          ];
          if (item.status === "succeeded") {
            next.succeeded_episodes = [...new Set([...base.succeeded_episodes, item.episode_no])].sort(
              (a, b) => a - b,
            );
            next.failed_episodes = base.failed_episodes.filter((no) => no !== item.episode_no);
          } else {
            next.failed_episodes = [...new Set([...base.failed_episodes, item.episode_no])].sort(
              (a, b) => a - b,
            );
            next.succeeded_episodes = base.succeeded_episodes.filter((no) => no !== item.episode_no);
          }
        }
        if (event.type === "episode_failed" && episode > 0) {
          next.failed_episodes = [...new Set([...base.failed_episodes, episode])].sort(
            (a, b) => a - b,
          );
          next.succeeded_episodes = base.succeeded_episodes.filter((no) => no !== episode);
        }
        return next;
      });
      // SSE 已自带最新摘要；仅当事件缺少摘要字段（旧后端）或到达终态时，
      // 才节流拉一次完整快照补齐 episode_results / recent_logs。
      const hasSummary = event.stage_detail !== undefined || event.episode_progress !== undefined;
      const terminal = event.status === "succeeded" || event.status === "failed";
      if (!hasSummary || terminal) {
        if (snapshotTimerRef.current) return;
        snapshotTimerRef.current = setTimeout(() => {
          snapshotTimerRef.current = null;
          void api
            .getIngestJob(event.job_id)
            .then((snapshot) => setJob(snapshot))
            .catch(() => undefined);
        }, terminal ? 0 : 2000);
      }
    },
    [seriesIdValue, seriesTitleValue],
  );

  const startStream = useCallback(
    (jobId: string) => {
      streamRef.current?.abort();
      const controller = subscribeIngestJobEvents(jobId, {
        onEvent: handleEvent,
        onError: (err) => setError("入库进度推送中断：" + errorText(err)),
        onClose: () => {
          void api
            .getIngestJob(jobId)
            .then((snapshot) => {
              setJob(snapshot);
              const episodes = snapshot.succeeded_episodes;
              if (episodes.length > 0) onIngested?.(snapshot.series_id, episodes);
            })
            .catch(() => undefined);
        },
      });
      streamRef.current = controller;
    },
    [handleEvent, onIngested],
  );

  useEffect(() => {
    startStreamRef.current = startStream;
    return () => {
      startStreamRef.current = null;
    };
  }, [startStream]);

  // 阶段日志自动滚动到底部。
  useEffect(() => {
    const node = logsRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [job?.recent_logs?.length]);

  const handlePreview = useCallback(async () => {
    const url = urlValue.trim();
    if (!url) {
      setError("请先粘贴作品目录 URL");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const data = await api.previewCatalog({
        source_url: url,
        series_id: entryMode === "incremental" ? seriesIdValue.trim() || undefined : undefined,
        series_title: seriesTitleValue.trim() || undefined,
      });
      setPreview(data);
      if (!seriesIdValue.trim()) setSeriesIdValue(data.suggested_series_id);
      if (!seriesTitleValue.trim()) setSeriesTitleValue(data.series_title);
      const pending = data.episodes
        .filter((item) => !item.already_ingested)
        .map((item) => item.episode_no);
      const suggested = pending.slice(0, 5);
      setRangeText(formatEpisodeRange(suggested.length > 0 ? suggested : data.episodes.slice(0, 5).map((item) => item.episode_no)));
      setNotice(
        `解析完成：${data.series_title || data.suggested_series_id}，共 ${data.episode_count} 话，已入库 ${
          data.episodes.filter((item) => item.already_ingested).length
        } 话`,
      );
    } catch (err) {
      setError("目录解析失败：" + errorText(err));
    } finally {
      setBusy(false);
    }
  }, [entryMode, seriesIdValue, seriesTitleValue, urlValue]);

  const handleRemoteIngest = useCallback(async () => {
    const id = seriesIdValue.trim();
    if (!id) {
      setError("请填写系列 ID");
      return;
    }
    const episodes = parseEpisodeRangeText(rangeText);
    if (!episodes) {
      setError("话次范围格式非法，请填写如 1-5 或 1,3,5");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    resetJob();
    try {
      const result = await api.startRemoteIngest({
        series_id: id,
        series_title: seriesTitleValue.trim() || undefined,
        source_url: urlValue.trim() || undefined,
        episodes: rangeText,
      });
      setJob(result.snapshot);
      startStream(result.job_id);
    } catch (err) {
      setError("提交抓取任务失败：" + errorText(err));
    } finally {
      setBusy(false);
    }
  }, [rangeText, resetJob, seriesIdValue, seriesTitleValue, startStream, urlValue]);

  const handleUploadIngest = useCallback(async () => {
    const id = seriesIdValue.trim();
    if (!id) {
      setError("请填写系列 ID");
      return;
    }
    if (files.length === 0) {
      setError("请先选择文件");
      return;
    }
    let episodeNo: number | undefined;
    if (uploadKind === "images") {
      const parsed = Number(imageEpisodeNo.trim());
      if (!Number.isInteger(parsed) || parsed < 1) {
        setError("话次号必须为正整数");
        return;
      }
      episodeNo = parsed;
    }
    setBusy(true);
    setError("");
    setNotice("");
    resetJob();
    try {
      const result = await api.uploadLocalIngest({
        series_id: id,
        series_title: seriesTitleValue.trim() || undefined,
        upload_mode: uploadKind,
        episode_no: episodeNo,
        files,
      });
      setJob(result.snapshot);
      startStream(result.job_id);
      setNotice(
        uploadKind === "zip"
          ? `已接收压缩包，共 ${result.episodes.length} 话待切图识图`
          : `已接收第 ${episodeNo} 话的 ${files.length} 张长图`,
      );
    } catch (err) {
      setError("提交上传任务失败：" + errorText(err));
    } finally {
      setBusy(false);
    }
  }, [files, imageEpisodeNo, resetJob, seriesIdValue, seriesTitleValue, startStream, uploadKind]);

  const handleFiles = useCallback((list: FileList | null) => {
    if (!list) return;
    const picked = Array.from(list);
    setFiles(picked);
    setError("");
    setNotice("");
  }, []);

  const ingestEpisodes = useMemo(() => {
    if (!job) return [] as number[];
    return [...job.succeeded_episodes].sort((a, b) => a - b);
  }, [job]);

  if (!open) return null;

  const jobRunning = job !== null && (job.status === "queued" || job.status === "running");
  const jobFinished = job !== null && (job.status === "succeeded" || job.status === "failed");

  const badges: EpisodeBadge[] = (() => {
    if (!job) return [];
    const numbers = new Set<number>([
      ...(job.requested_episodes ?? []),
      ...job.episode_results.map((item) => item.episode_no),
      ...Object.keys(episodeBadges).map((value) => Number(value)),
    ]);
    if (numbers.size === 0 && job.current_episode > 0) numbers.add(job.current_episode);
    return [...numbers]
      .sort((a, b) => a - b)
      .map((episode) => {
        const live = episodeBadges[episode];
        if (live) return { ...live, episode };
        const result = job.episode_results.find((item) => item.episode_no === episode);
        return {
          episode,
          status: result ? result.status : ("pending" as const),
          stage: result ? "done" : "queued",
        };
      });
  })();

  // 统计徽章：从 requested_episodes 补出尚在排队的待处理话次优先于概览计数。
  const episodeIndexText = (() => {
    if (!job) return "";
    const total = job.total_episodes || job.requested_episodes?.length || 0;
    const requested = job.requested_episodes ?? [];
    const currentIndex =
      job.current_episode_index ??
      (requested.length > 0 && job.current_episode > 0
        ? requested.indexOf(job.current_episode) + 1
        : Math.min((job.completed_episodes ?? 0) + 1, Math.max(total, 1)));
    return `总进度 ${job.progress}% · 第 ${currentIndex || 0}/${total} 话（当前：第 ${
      job.current_episode || 0
    } 话） · 已耗时 ${formatElapsed(job.elapsed_ms)}`;
  })();

  const stageKey = job?.stage ?? "queued";
  const activeStepIndex =
    job?.status === "succeeded"
      ? 3
      : stageKey === "s1_crawl"
        ? 0
        : stageKey === "s2_segment"
          ? 1
          : 2;
  const episodePercent =
    job?.episode_progress ??
    (job?.status === "succeeded" ? 100 : Math.max(0, Math.min(100, job?.progress ?? 0)));
  const liveLogs = [...(job?.recent_logs ?? [])];

  const toggleRangeEpisode = (episodeNo: number) => {
    const selected = new Set(parseEpisodeRangeText(rangeText) ?? []);
    if (selected.has(episodeNo)) selected.delete(episodeNo);
    else selected.add(episodeNo);
    setRangeText(formatEpisodeRange([...selected]));
  };
  const filteredExisting = existingEpisodes.filter((item) => {
    const status = existingStatus(item);
    if (existingFilter === "ready") return status === "ready";
    if (existingFilter === "none") return status === "none";
    return true;
  });

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="console-panel flex max-h-[90vh] w-full max-w-4xl flex-col">
        <div className="flex items-center justify-between border-b border-console-line px-5 py-3">
          <div>
            <h2 className="text-base font-semibold">导入漫画与实时入库</h2>
            <p className="text-xs text-console-muted">
              零命令行：URL 抓取或本地上传 → 自动切图识图 → 直接建选题
            </p>
          </div>
          <button
            type="button"
            className="rounded p-1 text-console-muted hover:bg-white/5 hover:text-white"
            onClick={onClose}
            title="关闭"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto px-5 py-4">
          {/* 进入态：导入全新漫画 / 为当前系列增量入库 */}
          <div className="flex flex-wrap gap-2">
            <ModeButton
              active={entryMode === "new"}
              icon={<Rocket className="h-3.5 w-3.5" />}
              label="导入全新漫画"
              onClick={() => setEntryMode("new")}
            />
            <ModeButton
              active={entryMode === "incremental"}
              icon={<CloudDownload className="h-3.5 w-3.5" />}
              label="为当前漫画增量入库新话次"
              onClick={() => setEntryMode("incremental")}
            />
          </div>

          {entryMode === "incremental" && (
            <div className="rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
              增量入库模式：复用已存在的系列 {seriesIdValue || "（未选系列）"}，只会新增话次，不覆盖既有语料。
            </div>
          )}

          {entryMode === "incremental" && existingEpisodes.length > 0 && (
            <div className="rounded-lg border border-console-line bg-console-panel-2/40 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="text-xs font-medium text-slate-200">
                  已有话次状态
                  <span className="ml-1.5 text-[11px] font-normal text-console-muted">
                    共 {existingEpisodes.length} 话 · 点未入库话次可直接填入下方「话次范围」
                  </span>
                </div>
                <div className="flex items-center gap-1 text-[10px]">
                  {(
                    [
                      ["none", "未入库"],
                      ["all", "全部"],
                      ["ready", "已入库"],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      className={
                        "rounded px-2 py-0.5 transition " +
                        (existingFilter === key
                          ? "bg-indigo-500/25 text-white"
                          : "text-console-muted hover:bg-white/5")
                      }
                      onClick={() => setExistingFilter(key)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>
              {existingLoading && (
                <div className="mt-1 flex items-center gap-1 text-[11px] text-console-muted">
                  <Loader2 className="h-3 w-3 animate-spin" /> 正在读取已有话次…
                </div>
              )}
              {filteredExisting.length === 0 ? (
                <div className="mt-2 text-[11px] text-console-muted">
                  {existingFilter === "none"
                    ? "没有未入库的话次——该漫画已全部入库。"
                    : existingFilter === "ready"
                      ? "还没有已入库的话次，请切到「未入库」选择要处理的话次。"
                      : "暂无话次。"}
                </div>
              ) : (
                <div className="mt-2 flex max-h-40 flex-wrap content-start gap-1.5 overflow-y-auto rounded border border-console-line/60 bg-black/20 p-1.5">
                  {filteredExisting.map((item) => {
                    const status = existingStatus(item);
                    const selected = (parseEpisodeRangeText(rangeText) ?? []).includes(
                      item.episode_no,
                    );
                    const ready = status === "ready";
                    const tooltip =
                      `第 ${item.episode_no} 话${item.title ? " · " + item.title : ""}` +
                      (ready
                        ? " · 已入库"
                        : status === "partial"
                          ? " · 仅完成部分步骤，可重新勾选补全"
                          : " · 未入库，点击勾选/取消") +
                      (item.used_by_projects?.length
                        ? ` · 已被项目 ${item.used_by_projects.join(", ")} 使用`
                        : "");
                    return (
                      <button
                        key={item.episode_no}
                        type="button"
                        disabled={ready || jobRunning}
                        title={tooltip}
                        aria-pressed={selected}
                        className={
                          "relative rounded px-1.5 py-0.5 text-[11px] transition " +
                          (ready
                            ? "cursor-default border border-emerald-500/50 bg-emerald-600/25 text-emerald-200"
                            : status === "partial"
                              ? "border border-dashed border-amber-500/60 bg-amber-500/10 text-amber-200 hover:bg-indigo-500/25 hover:text-white"
                              : "border border-console-line/70 bg-white/[0.04] text-slate-300 hover:bg-indigo-500/25 hover:text-white ") +
                          (selected && !ready ? " ring-1 ring-indigo-400" : "") +
                          (jobRunning ? " opacity-60" : "")
                        }
                        onClick={() => {
                          if (!ready) toggleRangeEpisode(item.episode_no);
                        }}
                      >
                        第{item.episode_no}话
                        {ready ? " ✓" : status === "partial" ? " · 未完" : selected ? " +" : ""}
                        {item.used_by_projects && item.used_by_projects.length > 0 && (
                          <span className="absolute right-0.5 top-0.5 h-1.5 w-1.5 rounded-full bg-sky-400" />
                        )}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {/* Tab 切换 */}
          <div className="flex gap-2 border-b border-console-line">
            <TabButton
              active={tab === "url"}
              icon={<CloudDownload className="h-3.5 w-3.5" />}
              label="网址抓取（WEBTOON / Naver）"
              onClick={() => setTab("url")}
            />
            <TabButton
              active={tab === "upload"}
              icon={<Upload className="h-3.5 w-3.5" />}
              label="本地上传（ZIP / 多图）"
              onClick={() => setTab("upload")}
            />
          </div>

          {error && (
            <div className="rounded-md border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-300">
              {error}
            </div>
          )}
          {notice && (
            <div className="rounded-md border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-sm text-emerald-200">
              {notice}
            </div>
          )}

          <div className="grid gap-3 md:grid-cols-2">
            <label className="block">
              <span className="mb-0.5 block text-[11px] text-console-muted">系列 ID</span>
              <input
                className="console-input w-full"
                value={seriesIdValue}
                placeholder="如 my_comic"
                onChange={(event) => setSeriesIdValue(event.target.value)}
              />
            </label>
            <label className="block">
              <span className="mb-0.5 block text-[11px] text-console-muted">作品名称（可选）</span>
              <input
                className="console-input w-full"
                value={seriesTitleValue}
                placeholder="如 雨夜追踪"
                onChange={(event) => setSeriesTitleValue(event.target.value)}
              />
            </label>
          </div>

          {tab === "url" && (
            <div className="space-y-3">
              <div>
                <span className="mb-0.5 block text-[11px] text-console-muted">作品目录 URL</span>
                <div className="flex gap-2">
                  <input
                    className="console-input flex-1"
                    value={urlValue}
                    placeholder="https://www.webtoons.com/zh-hans/fiction/... 或 Naver 作品页"
                    onChange={(event) => {
                      urlTouchedRef.current = true;
                      setUrlValue(event.target.value);
                    }}
                  />
                  <button
                    type="button"
                    disabled={busy}
                    className="rounded-md border border-console-line px-3 py-1.5 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50"
                    onClick={() => void handlePreview()}
                  >
                    解析目录
                  </button>
                </div>
              </div>

              {preview && (
                <div className="rounded-lg border border-console-line bg-console-panel-2/40 p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="text-sm font-medium">
                      {preview.series_title || preview.suggested_series_id}
                      <span className="ml-2 text-[11px] text-console-muted">
                        {preview.source_platform} · 共 {preview.episode_count} 话
                      </span>
                    </div>
                  </div>
                  <div className="mt-2 flex max-h-40 flex-wrap gap-1.5 overflow-y-auto">
                    {preview.episodes.map((item) => (
                      <span
                        key={item.episode_no}
                        title={item.title}
                        className={
                          "rounded px-1.5 py-0.5 text-[11px] " +
                          (item.already_ingested
                            ? "bg-emerald-600/25 text-emerald-200"
                            : "bg-white/5 text-slate-300")
                        }
                      >
                        第{item.episode_no}话
                        {item.already_ingested ? " ✓" : ""}
                      </span>
                    ))}
                  </div>
                </div>
              )}

              <div>
                <span className="mb-0.5 block text-[11px] text-console-muted">
                  话次范围（支持 1-5、1-3,5、1,2,3）
                </span>
                <div className="flex gap-2">
                  <input
                    className="console-input flex-1"
                    value={rangeText}
                    placeholder="如 1-5"
                    onChange={(event) => setRangeText(event.target.value)}
                  />
                  <button
                    type="button"
                    disabled={busy || jobRunning}
                    className="flex items-center gap-1 rounded-md bg-indigo-500 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
                    onClick={() => void handleRemoteIngest()}
                  >
                    {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                    开始抓取并识图
                  </button>
                </div>
              </div>
            </div>
          )}

          {tab === "upload" && (
            <div className="space-y-3">
              <div className="flex gap-2">
                <ModeButton
                  active={uploadKind === "zip"}
                  icon={<FileArchive className="h-3.5 w-3.5" />}
                  label="多话压缩包（.zip）"
                  onClick={() => {
                    setUploadKind("zip");
                    setFiles([]);
                  }}
                />
                <ModeButton
                  active={uploadKind === "images"}
                  icon={<FolderOpen className="h-3.5 w-3.5" />}
                  label="单话多图上传"
                  onClick={() => {
                    setUploadKind("images");
                    setFiles([]);
                  }}
                />
              </div>

              <div className="rounded-md border border-console-line bg-console-panel-2/40 px-3 py-2 text-[11px] text-console-muted">
                {uploadKind === "zip"
                  ? "支持 ep_001/、ep_002/ 分话子目录，也支持单话图片打包"
                  : "选择本话全部长图（可多选），系统会自动切分镜并识图"}
              </div>

              {uploadKind === "images" && (
                <label className="block">
                  <span className="mb-0.5 block text-[11px] text-console-muted">话次号</span>
                  <input
                    className="console-input w-32"
                    value={imageEpisodeNo}
                    onChange={(event) => setImageEpisodeNo(event.target.value)}
                    placeholder="1"
                  />
                </label>
              )}

              <div
                className={
                  "rounded-lg border border-dashed px-4 py-6 text-center transition " +
                  (dragOver
                    ? "border-indigo-400 bg-indigo-500/10"
                    : "border-console-line bg-console-panel-2/30")
                }
                onDragOver={(event) => {
                  event.preventDefault();
                  setDragOver(true);
                }}
                onDragLeave={() => setDragOver(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setDragOver(false);
                  handleFiles(event.dataTransfer.files);
                }}
              >
                <input
                  ref={fileInputRef}
                  type="file"
                  className="hidden"
                  multiple={uploadKind === "images"}
                  accept={uploadKind === "zip" ? ".zip" : "image/*"}
                  onChange={(event) => handleFiles(event.target.files)}
                />
                <button
                  type="button"
                  className="flex items-center justify-center gap-2 text-sm text-slate-200"
                  onClick={() => fileInputRef.current?.click()}
                >
                  <Upload className="h-4 w-4" />
                  点击选择文件，或把文件拖到这里
                </button>
                {files.length > 0 && (
                  <div className="mt-2 text-[11px] text-console-muted">
                    已选择 {files.length} 个文件：{files.map((file) => file.name).join("、")}
                  </div>
                )}
              </div>

              <button
                type="button"
                disabled={busy || jobRunning || files.length === 0}
                className="flex w-full items-center justify-center gap-2 rounded-md bg-indigo-500 px-3 py-2 text-sm font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
                onClick={() => void handleUploadIngest()}
              >
                {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
                上传并自动切图识图
              </button>
            </div>
          )}

          {/* SSE 实时入库进度面板 */}
          {job && (
            <div className="rounded-lg border border-console-line bg-console-panel-2/40 p-3">
              <div className="flex items-center justify-between text-sm">
                <span className="font-medium">
                  入库进度 · {job.series_title || job.series_id}
                </span>
                <span className="text-[11px] text-console-muted">
                  {job.status === "succeeded"
                    ? "已完成"
                    : job.status === "failed"
                      ? "失败"
                      : "进行中"}
                </span>
              </div>

              <div className="mt-2 h-2 w-full overflow-hidden rounded-full bg-white/10">
                <div
                  className="h-full rounded-full bg-indigo-500 transition-all"
                  style={{ width: `${Math.max(0, Math.min(100, job.progress))}%` }}
                />
              </div>
              <div className="mt-1 text-[11px] text-console-muted">
                {episodeIndexText}
              </div>

              {/* 3 步阶段进度条 */}
              <div className="mt-2 grid grid-cols-3 gap-1.5">
                {INGEST_STEPS.map((step, index) => {
                  const done = activeStepIndex > index || job.status === "succeeded";
                  const active = activeStepIndex === index && job.status !== "succeeded";
                  return (
                    <div
                      key={step.key}
                      className={
                        "rounded border px-2 py-1 text-[11px] " +
                        (done
                          ? "border-emerald-500/50 bg-emerald-500/15 text-emerald-200"
                          : active
                            ? "border-indigo-400/70 bg-indigo-500/15 text-indigo-100"
                            : "border-console-line bg-white/[0.03] text-console-muted")
                      }
                    >
                      <span className="flex items-center gap-1">
                        {done && <CheckCircle2 className="h-3 w-3 shrink-0" />}
                        {active && <Loader2 className="h-3 w-3 shrink-0 animate-spin" />}
                        {step.label}
                      </span>
                    </div>
                  );
                })}
              </div>
              {job.stage_detail && (
                <div className="mt-1.5 text-[11px] text-sky-200/90">{job.stage_detail}</div>
              )}
              {jobRunning && (
                <div className="mt-1.5">
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-white/10">
                    <div
                      className="h-full rounded-full bg-sky-400 transition-all"
                      style={{ width: `${Math.max(0, Math.min(100, episodePercent))}%` }}
                    />
                  </div>
                  <div className="mt-0.5 flex justify-between text-[10px] text-console-muted">
                    <span>当前话内进度</span>
                    <span>{episodePercent}%</span>
                  </div>
                </div>
              )}
              {!jobRunning && !jobFinished && job.message && (
                <div className="mt-1 text-[11px] text-console-muted">{job.message}</div>
              )}

              {badges.length > 0 && (
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {badges.map((badge) => (
                    <span
                      key={badge.episode}
                      className={
                        "flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] " +
                        (badge.status === "succeeded"
                          ? "bg-emerald-600/25 text-emerald-200"
                          : badge.status === "failed"
                            ? "bg-red-600/25 text-red-200"
                            : badge.status === "running"
                              ? STAGE_BADGE[badge.stage] ?? "bg-sky-600/30 text-sky-200"
                              : "bg-white/5 text-slate-400")
                      }
                    >
                      第{badge.episode}话
                      {badge.status === "succeeded" ? <CheckCircle2 className="h-3 w-3" /> : null}
                      {badge.status === "failed" ? <XCircle className="h-3 w-3" /> : null}
                      {badge.status === "running"
                        ? badge.stage === "s1_crawl"
                          ? "抓图中"
                          : badge.stage === "s2_segment"
                            ? "切图中"
                            : badge.stage === "s3_vision"
                              ? `识图 ${
                                  job.current_episode === badge.episode
                                    ? `${episodePercent}%`
                                    : "中"
                                }`
                              : badge.stage || STAGE_LABELS[badge.stage] || "处理中"
                        : null}
                      {badge.status === "pending" ? "待处理" : null}
                    </span>
                  ))}
                </div>
              )}

              <div className="mt-2 grid grid-cols-3 gap-2 text-center text-[11px]">
                <Stat label="总有效格数" value={job.valid_panels} />
                <Stat label="VLM 缓存命中" value={job.cache_hits} />
                <Stat label="VLM 新请求" value={job.vlm_calls} />
              </div>

              {liveLogs.length > 0 && (
                <div className="mt-2">
                  <div className="mb-1 flex items-center justify-between text-[11px] text-console-muted">
                    <span>实时阶段日志</span>
                    <span>{liveLogs.length} 条</span>
                  </div>
                  <div
                    ref={logsRef}
                    className="max-h-36 overflow-y-auto rounded border border-console-line/60 bg-black/30 p-2 font-mono text-[11px] leading-relaxed text-slate-300"
                  >
                    {liveLogs.map((entry) => (
                      <div key={entry.seq} className="whitespace-pre-wrap break-all">
                        <span className="text-slate-500">
                          {String(entry.timestamp || "").slice(11, 19) || "--:--:--"}{" "}
                          {entry.episode_no > 0 ? `第${entry.episode_no}话 ` : ""}
                        </span>
                        {entry.message}
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {job.error && (
                <div className="mt-2 flex items-start gap-1 text-[11px] text-red-300">
                  <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
                  {job.error}
                </div>
              )}

              {jobFinished && ingestEpisodes.length > 0 && (
                <button
                  type="button"
                  className="mt-3 flex w-full items-center justify-center gap-2 rounded-md border border-indigo-500/60 bg-indigo-500/15 px-3 py-2 text-sm font-medium text-indigo-100 hover:bg-indigo-500/25"
                  onClick={() => onCreateProject?.(job.series_id, ingestEpisodes)}
                >
                  立即用这些话次新建选题项目 →
                </button>
              )}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between border-t border-console-line px-5 py-3">
          <div className="text-[11px] text-console-muted">
            切图与识图在后端后台执行，页面可继续操作其他系列。
          </div>
          <button
            type="button"
            className="rounded-md border border-console-line px-3 py-1.5 text-sm text-slate-200 hover:bg-white/5"
            onClick={onClose}
          >
            关闭
          </button>
        </div>
      </div>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: number }) {
  return (
    <div className="rounded border border-console-line bg-white/5 px-2 py-1.5">
      <div className="text-console-muted">{label}</div>
      <div className="text-sm font-semibold text-console-ink">{value}</div>
    </div>
  );
}

function ModeButton({
  active,
  icon,
  label,
  onClick,
}: {
  active: boolean;
  icon: ReactNode;
  label: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={
        "flex items-center gap-1.5 rounded-md border px-3 py-1.5 text-xs transition " +
        (active
          ? "border-indigo-500/70 bg-indigo-500/15 text-white"
          : "border-console-line bg-console-panel text-console-muted hover:bg-white/5")
      }
    >
      {icon}
      {label}
    </button>
  );
}

function TabButton({
  active,
  icon,
  label,
  onClick,
}: {
  active: boolean;
  icon: ReactNode;
  label: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={
        "flex items-center gap-1.5 border-b-2 px-3 py-2 text-sm transition " +
        (active
          ? "border-indigo-500 text-console-ink"
          : "border-transparent text-console-muted hover:text-console-ink")
      }
    >
      {icon}
      {label}
    </button>
  );
}
