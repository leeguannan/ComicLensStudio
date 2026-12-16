/**
 * 卡点 #3：合规红绿灯仪表盘 + 草稿快审（540p @ 15fps）+ 终版导出（1080p @ 30fps, -14 LUFS）。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clapperboard,
  Download,
  Film,
  Loader2,
  Lock,
  Music,
  PlayCircle,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Unlock,
  Upload,
  Volume2,
  XCircle,
} from "lucide-react";
import { ApiError, api, subscribeJobEvents } from "../api/client";
import type {
  BgmItem,
  ComplianceMetricResult,
  ComplianceStatusResponse,
  JobEvent,
  JobStage,
  OutputsResponse,
  RenderJob,
  RenderMode,
} from "../types/api";

interface Props {
  seriesId: string;
  projectId: string;
  onChanged: () => void;
}

const STAGE_LABELS: Record<JobStage, string> = {
  visual_cards: "生成视觉卡",
  tts: "TTS 合成",
  timeline: "拼时间轴",
  render: "FFmpeg 渲染",
  done: "完成",
};

const STAGE_ORDER: JobStage[] = ["visual_cards", "tts", "timeline", "render", "done"];

const METRIC_TITLES: Record<string, string> = {
  commentary_char_ratio: "解说字数占比",
  unique_panel_quote_ratio: "去重原画引用占比",
  max_consecutive_raw_panels: "连续原画直出上限",
  visual_card_duration_ratio: "视觉卡时长占比",
  no_ending_spoiler: "片尾防剧透",
};

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

function formatValue(metric: ComplianceMetricResult): string {
  if (typeof metric.actual_value === "boolean") return metric.actual_value ? "通过" : "不通过";
  return typeof metric.actual_value === "number" ? metric.actual_value.toFixed(3) : String(metric.actual_value);
}

function formatBytes(bytes: number): string {
  if (!bytes) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export default function Gate3ComplianceExportView({ seriesId, projectId, onChanged }: Props) {
  const [compliance, setCompliance] = useState<ComplianceStatusResponse | null>(null);
  const [outputs, setOutputs] = useState<OutputsResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [missingScript, setMissingScript] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [notice, setNotice] = useState<string>("");

  const [draftJob, setDraftJob] = useState<RenderJob | null>(null);
  const [finalJob, setFinalJob] = useState<RenderJob | null>(null);
  const [draftStarting, setDraftStarting] = useState<boolean>(false);
  const [finalStarting, setFinalStarting] = useState<boolean>(false);

  const [overrideOpen, setOverrideOpen] = useState<boolean>(false);
  const [overrideReason, setOverrideReason] = useState<string>("");
  const [overrideSubmitting, setOverrideSubmitting] = useState<boolean>(false);

  const [bgmItems, setBgmItems] = useState<BgmItem[]>([]);
  const [bgmOpen, setBgmOpen] = useState<boolean>(false);
  const [bgmAnalysis, setBgmAnalysis] = useState<string>("");
  const [bgmDrama, setBgmDrama] = useState<string>("");
  const [bgmUploading, setBgmUploading] = useState<boolean>(false);
  const [bgmError, setBgmError] = useState<string>("");
  const bgmFileRef = useRef<HTMLInputElement | null>(null);
  const bgmAudioRef = useRef<HTMLAudioElement | null>(null);

  const [progress, setProgress] = useState<number>(0);
  const [stageText, setStageText] = useState<string>("");
  const abortRefs = useRef<Record<string, AbortController | null>>({});
  const mountedRef = useRef<boolean>(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      for (const controller of Object.values(abortRefs.current)) controller?.abort();
    };
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    setNotice("");
    try {
      const [compRes, outRes] = await Promise.allSettled([
        api.getCompliance(seriesId, projectId),
        api.getOutputs(seriesId, projectId),
      ]);
      if (compRes.status === "fulfilled") {
        setCompliance(compRes.value);
        setMissingScript(false);
      } else {
        const err = compRes.reason;
        if (err instanceof ApiError && err.status === 404) {
          setCompliance(null);
          setMissingScript(true);
        } else {
          setError("加载合规报告失败：" + errorText(err));
        }
      }
      if (outRes.status === "fulfilled") setOutputs(outRes.value);
    } finally {
      setLoading(false);
    }
  }, [projectId, seriesId]);

  useEffect(() => {
    void load();
  }, [load]);

  const loadBgm = useCallback(async () => {
    try {
      const res = await api.listBgm(seriesId);
      if (!mountedRef.current) return;
      setBgmItems(res.items ?? []);
    } catch (err) {
      if (!mountedRef.current) return;
      setBgmError("BGM 列表加载失败：" + errorText(err));
    }
  }, [seriesId]);

  useEffect(() => {
    void loadBgm();
  }, [loadBgm]);

  const uploadBgm = useCallback(
    async (file: File) => {
      setBgmUploading(true);
      setBgmError("");
      try {
        const uploaded = await api.uploadBgm(seriesId, file);
        if (!mountedRef.current) return;
        setBgmItems((current) => {
          const rest = current.filter((item) => item.relpath !== uploaded.relpath);
          return [...rest, uploaded].sort((a, b) => a.filename.localeCompare(b.filename));
        });
        setNotice(`已上传 BGM：${uploaded.filename}`);
      } catch (err) {
        if (!mountedRef.current) return;
        setBgmError("BGM 上传失败：" + errorText(err));
      } finally {
        if (mountedRef.current) setBgmUploading(false);
      }
    },
    [seriesId],
  );

  /** 原地试听：同一时刻只允许一个 BGM 播放。 */
  const previewBgm = useCallback((item: BgmItem | undefined) => {
    const audio = bgmAudioRef.current;
    if (!audio) return;
    if (!item) {
      audio.pause();
      audio.removeAttribute("src");
      return;
    }
    if (audio.getAttribute("src") === item.audio_url && !audio.paused) {
      audio.pause();
      return;
    }
    audio.src = item.audio_url;
    void audio.play().catch(() => {
      if (mountedRef.current) setBgmError("BGM 试听失败，请确认浏览器允许自动播放。");
    });
  }, []);

  const refreshOutputs = useCallback(async () => {
    try {
      const outRes = await api.getOutputs(seriesId, projectId);
      if (mountedRef.current) setOutputs(outRes);
    } catch {
      // 输出刷新失败不覆盖主错误
    }
  }, [projectId, seriesId]);

  const listenJob = useCallback(
    (job: RenderJob, mode: RenderMode) => {
      abortRefs.current[mode]?.abort();
      const controller = subscribeJobEvents(job.job_id, {
        onEvent: (event: JobEvent) => {
          if (!mountedRef.current) return;
          if (mode === "draft") {
            setDraftJob((current) => (current ? { ...current, ...event } : current));
            setProgress(event.progress ?? 0);
            setStageText(`${STAGE_LABELS[event.stage] ?? event.stage} · ${event.message ?? ""} · ${Math.round(event.progress ?? 0)}%`);
          } else {
            setFinalJob((current) => (current ? { ...current, ...event } : current));
            setProgress(event.progress ?? 0);
            setStageText(`${STAGE_LABELS[event.stage] ?? event.stage} · ${event.message ?? ""} · ${Math.round(event.progress ?? 0)}%`);
          }
          if (event.status === "succeeded" || event.status === "failed") {
            void refreshOutputs();
            if (event.status === "succeeded") {
              setNotice(
                mode === "draft"
                  ? "草稿快审版渲染完成，可在下方播放器观看。"
                  : "终版 1080p 成片渲染完成，可播放或下载。",
              );
            } else {
              setError(`${mode === "draft" ? "草稿" : "终版"}渲染失败：${event.message || "未知错误"}`);
            }
            onChanged();
          }
        },
        onError: (err) => {
          if (!mountedRef.current) return;
          // SSE 断开时退化为轮询一次任务状态
          void api
            .getJob(job.job_id)
            .then((latest) => {
              if (!mountedRef.current) return;
              if (mode === "draft") setDraftJob(latest);
              else setFinalJob(latest);
              if (latest.status === "succeeded" || latest.status === "failed") void refreshOutputs();
            })
            .catch(() => setError("进度订阅断开：" + errorText(err)));
        },
      });
      abortRefs.current[mode] = controller;
    },
    [onChanged, refreshOutputs],
  );

  const submitRender = async (mode: RenderMode) => {
    if (mode === "draft") setDraftStarting(true);
    else setFinalStarting(true);
    setError("");
    setNotice("");
    setProgress(0);
    setStageText("提交渲染任务…");
    try {
      const job = await api.submitRender(seriesId, projectId, {
        mode,
        ...(bgmAnalysis ? { bgm_analysis: bgmAnalysis } : {}),
        ...(bgmDrama ? { bgm_drama: bgmDrama } : {}),
      });
      if (mode === "draft") {
        setDraftJob(job);
        setStageText(job.message || "任务已入队");
      } else {
        setFinalJob(job);
        setStageText(job.message || "任务已入队");
      }
      listenJob(job, mode);
      onChanged();
    } catch (err) {
      setError(`${mode === "draft" ? "草稿" : "终版"}渲染提交失败：` + errorText(err));
      setStageText("");
    } finally {
      if (mode === "draft") setDraftStarting(false);
      else setFinalStarting(false);
    }
  };

  const submitOverride = async () => {
    const reason = overrideReason.trim();
    if (reason.length < 6) {
      setError("人工放行理由至少需要 6 个字。");
      return;
    }
    setOverrideSubmitting(true);
    setError("");
    try {
      const updated = await api.submitOverride(seriesId, projectId, reason);
      setCompliance(updated);
      setOverrideOpen(false);
      setOverrideReason("");
      setNotice("已记录人工强制放行理由，终版导出已解锁。");
      onChanged();
    } catch (err) {
      setError("提交人工放行失败：" + errorText(err));
    } finally {
      setOverrideSubmitting(false);
    }
  };

  const report = compliance?.compliance_report ?? null;
  const metrics = report?.metrics ?? [];
  const allPassed = Boolean(compliance?.all_passed);
  const overrideUnlocked = Boolean(compliance?.manual_override) || allPassed;
  const finalUnlocked = allPassed || Boolean(compliance?.manual_override);

  const draftJobActive = draftJob?.status === "queued" || draftJob?.status === "running";
  const finalJobActive = finalJob?.status === "queued" || finalJob?.status === "running";

  if (loading) {
    return (
      <div className="console-panel flex min-h-[240px] items-center justify-center gap-2 text-sm text-console-muted">
        <Loader2 className="h-4 w-4 animate-spin" /> 正在加载合规报告与产出…
      </div>
    );
  }

  if (missingScript) {
    return (
      <div className="console-panel flex min-h-[320px] flex-col items-center justify-center gap-3 p-8 text-center">
        <ShieldAlert className="h-8 w-8 text-amber-400" />
        <div className="text-sm font-medium">尚未生成双轨脚本，无法评估合规</div>
        <p className="max-w-md text-xs text-console-muted">
          请回到卡点 #2 生成并保存脚本后，再进入合规门禁与成片导出。
        </p>
        <button
          type="button"
          className="flex items-center gap-2 rounded-md border border-console-line px-4 py-2 text-sm text-slate-200 hover:bg-white/5"
          onClick={() => void load()}
        >
          <RefreshCw className="h-4 w-4" /> 重新加载
        </button>
      </div>
    );
  }

  return (
    <div className="space-y-4">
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

      {/* 合规仪表盘 */}
      <section className="console-panel p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="flex items-center gap-2 text-sm font-semibold">
              <ShieldCheck className="h-4 w-4 text-indigo-400" />
              5 项硬合规指标仪表盘
            </h3>
            <p className="mt-0.5 text-xs text-console-muted">
              时长口径：{report?.duration_source === "actual_tts" ? "actual_tts（实测 TTS 时长）" : "estimated（估算时长）"}
              {compliance?.stale && (
                <span className="ml-2 text-amber-300">脚本已修改，报告待复算（请回卡点 #2 保存）</span>
              )}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <span
              className={
                "rounded-md px-3 py-1 text-xs font-medium " +
                (allPassed
                  ? "bg-emerald-500/15 text-emerald-300"
                  : compliance?.manual_override
                    ? "bg-amber-500/15 text-amber-300"
                    : "bg-red-500/15 text-red-300")
              }
            >
              {allPassed
                ? `5/5 全绿，可导出终版`
                : compliance?.manual_override
                  ? `红灯 · 已人工放行`
                  : `${metrics.filter((m) => m.passed).length}/${metrics.length} 绿灯 · 终版阻断`}
            </span>
            <button
              type="button"
              className="flex items-center gap-1 rounded border border-console-line px-2 py-1 text-xs text-slate-300 hover:bg-white/5"
              onClick={() => void load()}
            >
              <RefreshCw className="h-3.5 w-3.5" /> 刷新
            </button>
          </div>
        </div>

        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-5">
          {metrics.map((metric) => (
            <div
              key={metric.metric_id}
              className={
                "rounded-xl border p-3 " +
                (metric.passed
                  ? "border-emerald-500/35 bg-emerald-500/5"
                  : "border-red-500/45 bg-red-500/10")
              }
            >
              <div className="flex items-center justify-between">
                <span className="text-xs text-console-muted">
                  {METRIC_TITLES[metric.metric_id] ?? metric.label}
                </span>
                {metric.passed ? (
                  <CheckCircle2 className="h-4 w-4 text-emerald-400" />
                ) : (
                  <XCircle className="h-4 w-4 text-red-400" />
                )}
              </div>
              <div className="mt-1 font-mono text-[11px] text-console-muted">{metric.metric_id}</div>
              <div className={"mt-2 text-2xl font-semibold " + (metric.passed ? "text-emerald-200" : "text-red-200")}>
                {formatValue(metric)}
              </div>
              <div className="mt-1 text-[11px] text-console-muted">阈值：{metric.threshold_desc}</div>
              <div className="mt-2 line-clamp-3 text-[11px] text-slate-300" title={metric.details}>
                {metric.details || "—"}
              </div>
            </div>
          ))}
        </div>
      </section>

      {/* 双声场 BGM 配置（可选） */}
      <section className="console-panel p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <button
            type="button"
            className="flex items-center gap-2 text-sm font-semibold"
            onClick={() => setBgmOpen((v) => !v)}
          >
            <Music className="h-4 w-4 text-emerald-400" />
            双声场 BGM 配置（可选）
            <span className="rounded bg-white/5 px-1.5 py-0.5 text-[10px] font-normal text-console-muted">
              {bgmOpen ? "收起" : "展开"}
            </span>
          </button>
          <div className="flex items-center gap-2">
            <input
              ref={bgmFileRef}
              type="file"
              accept=".wav,.mp3,.m4a,.ogg,audio/wav,audio/mpeg,audio/mp4,audio/ogg"
              className="hidden"
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) void uploadBgm(file);
              }}
            />
            <button
              type="button"
              disabled={bgmUploading}
              className="flex items-center gap-1.5 rounded-md border border-console-line px-3 py-1.5 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50"
              onClick={() => bgmFileRef.current?.click()}
            >
              {bgmUploading ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Upload className="h-3.5 w-3.5" />
              )}
              {bgmUploading ? "上传中…" : "上传新 BGM（WAV / MP3 / M4A / OGG）"}
            </button>
          </div>
        </div>

        {bgmError && (
          <div className="mt-2 rounded-md border border-red-500/40 bg-red-500/10 px-3 py-1.5 text-xs text-red-300">
            {bgmError}
          </div>
        )}

        {bgmOpen && (
          <div className="mt-3 grid gap-3 md:grid-cols-2">
            <BgmSelect
              label="分析干声轨（analysis_dry）"
              value={bgmAnalysis}
              items={bgmItems}
              onChange={setBgmAnalysis}
              onPreview={previewBgm}
            />
            <BgmSelect
              label="戏剧切片轨（drama_clip）"
              value={bgmDrama}
              items={bgmItems}
              onChange={setBgmDrama}
              onPreview={previewBgm}
            />
          </div>
        )}

        <audio ref={bgmAudioRef} className="hidden" preload="none" />
      </section>

      {/* 草稿快审区 */}
      <section className="console-panel p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="flex items-center gap-2 text-sm font-semibold">
              <Clapperboard className="h-4 w-4 text-amber-400" />
              草稿快审区（540p @ 15fps，红灯也可渲染）
            </h3>
            <p className="text-xs text-console-muted">
              快速检查“旁白 ⇄ 切片”的听觉反差与节奏；草稿不消耗终版门禁。
            </p>
          </div>
          <button
            type="button"
            disabled={draftStarting || draftJobActive}
            className="flex items-center gap-2 rounded-md bg-amber-500/90 px-4 py-2 text-sm font-medium text-[#1a1206] hover:bg-amber-400 disabled:opacity-50"
            onClick={() => void submitRender("draft")}
          >
            {draftStarting || draftJobActive ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <PlayCircle className="h-4 w-4" />
            )}
            {draftStarting
              ? "提交中…"
              : draftJobActive
                ? "草稿渲染中…"
                : outputs?.draft?.ready
                  ? "重新渲染草稿快审版（540p @ 15fps）"
                  : "渲染草稿快审版（540p @ 15fps）"}
          </button>
        </div>

        {draftJob && (
          <JobProgress
            job={draftJob}
            progress={progress}
            stageText={stageText}
          />
        )}

        {outputs?.draft?.ready && outputs.draft.url && (
          <div className="mt-3">
            <div className="mb-1 flex items-center justify-between text-xs text-console-muted">
              <span>草稿快审版 · {formatBytes(outputs.draft.size_bytes)} · 更新于 {outputs.draft.updated_at}</span>
              <a
                href={outputs.draft.url}
                target="_blank"
                rel="noreferrer"
                className="text-indigo-300 hover:underline"
              >
                新窗口打开
              </a>
            </div>
            <video
              key={outputs.draft.url + outputs.draft.updated_at}
              className="aspect-video w-full max-w-3xl rounded-lg border border-console-line bg-black"
              src={outputs.draft.url}
              controls
              playsInline
            />
          </div>
        )}
      </section>

      {/* 终版导出门禁区 */}
      <section className="console-panel p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="flex items-center gap-2 text-sm font-semibold">
              <Film className="h-4 w-4 text-indigo-400" />
              终版导出门禁区（1080p @ 30fps · -14 LUFS）
            </h3>
            <p className="text-xs text-console-muted">
              5 项全绿时直接解锁；存在红灯需填写 ≥6 字理由人工强制放行。
            </p>
          </div>
          <button
            type="button"
            disabled={!finalUnlocked || finalStarting || finalJobActive}
            className={
              "flex items-center gap-2 rounded-md px-4 py-2 text-sm font-medium transition " +
              (finalUnlocked
                ? "bg-indigo-500 text-white hover:bg-indigo-400 disabled:opacity-50"
                : "cursor-not-allowed border border-console-line bg-slate-800 text-slate-500")
            }
            onClick={() => void submitRender("final")}
            title={finalUnlocked ? "提交终版渲染任务" : "存在红灯，需先人工强制放行"}
          >
            {!finalUnlocked ? (
              <Lock className="h-4 w-4" />
            ) : finalStarting || finalJobActive ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <Download className="h-4 w-4" />
            )}
            {!finalUnlocked
              ? "存在红灯 · 终版导出已锁定"
              : finalStarting
                ? "提交中…"
                : finalJobActive
                  ? "终版渲染中…"
                  : "导出终版 1080p 成片（-14 LUFS）"}
          </button>
        </div>

        {!allPassed && (
          <div className="rounded-lg border border-red-500/30 bg-red-500/5 p-3">
            {!overrideUnlocked ? (
              <>
                <div className="flex items-center gap-2 text-xs text-red-300">
                  <AlertTriangle className="h-4 w-4" />
                  以下指标为红灯：
                  {metrics
                    .filter((m) => !m.passed)
                    .map((m) => m.label || m.metric_id)
                    .join("、")}
                </div>
                <button
                  type="button"
                  className="mt-2 flex items-center gap-1.5 rounded-md border border-amber-500/40 px-3 py-1.5 text-xs text-amber-300 hover:bg-amber-500/10"
                  onClick={() => setOverrideOpen((v) => !v)}
                >
                  <Unlock className="h-3.5 w-3.5" />
                  {overrideOpen ? "收起人工审核强制放行" : "人工审核强制放行"}
                </button>
                {overrideOpen && (
                  <div className="mt-2 space-y-2">
                    <textarea
                      className="console-input h-20 w-full text-sm"
                      placeholder="填写人工放行理由（至少 6 个字），将写入合规报告留档。"
                      value={overrideReason}
                      onChange={(event) => setOverrideReason(event.target.value)}
                    />
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        disabled={overrideSubmitting || overrideReason.trim().length < 6}
                        className="flex items-center gap-1.5 rounded-md bg-amber-500 px-3 py-1.5 text-xs font-medium text-[#1a1206] hover:bg-amber-400 disabled:opacity-50"
                        onClick={() => void submitOverride()}
                      >
                        {overrideSubmitting ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <ShieldAlert className="h-3.5 w-3.5" />
                        )}
                        提交理由并解锁终版导出
                      </button>
                      <span className="text-[11px] text-console-muted">
                        当前 {overrideReason.trim().length} 字 / 至少 6 字
                      </span>
                    </div>
                  </div>
                )}
              </>
            ) : (
              <div className="flex items-center gap-2 text-xs text-amber-300">
                <AlertTriangle className="h-4 w-4" />
                已人工强制放行，理由：{compliance?.override_reason || "—"}
              </div>
            )}
          </div>
        )}

        {finalJob && <JobProgress job={finalJob} progress={progress} stageText={stageText} />}

        {outputs?.final?.ready && outputs.final.url && (
          <div className="mt-3">
            <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-xs text-console-muted">
              <span>
                终版 1080p 成片 · {formatBytes(outputs.final.size_bytes)} · 更新于 {outputs.final.updated_at}
              </span>
              <a
                href={outputs.final.url}
                download={`${projectId}_final.mp4`}
                className="flex items-center gap-1.5 rounded-md border border-indigo-500/50 px-3 py-1.5 text-xs text-indigo-200 hover:bg-indigo-500/15"
              >
                <Download className="h-3.5 w-3.5" />
                下载 final.mp4
              </a>
            </div>
            <video
              key={outputs.final.url + outputs.final.updated_at}
              className="aspect-video w-full max-w-3xl rounded-lg border border-console-line bg-black"
              src={outputs.final.url}
              controls
              playsInline
            />
          </div>
        )}

        {/* 缓存命中率统计 */}
        {finalJob && finalJob.status === "succeeded" && (
          <div className="mt-3 grid gap-2 text-xs md:grid-cols-3">
            <div className="rounded-lg border border-console-line bg-console-panel-2/40 px-3 py-2">
              <div className="text-console-muted">TTS 缓存命中率</div>
              <div className="mt-0.5 text-lg font-semibold text-emerald-300">
                {(Number(finalJob.tts_cache_hit_rate ?? 0) * 100).toFixed(1)}%
              </div>
              <div className="text-[11px] text-console-muted">
                命中 {finalJob.tts_cache_hits ?? 0} · 未命中 {finalJob.tts_cache_misses ?? 0}
              </div>
            </div>
            <div className="rounded-lg border border-console-line bg-console-panel-2/40 px-3 py-2">
              <div className="text-console-muted">渲染段缓存命中率</div>
              <div className="mt-0.5 text-lg font-semibold text-emerald-300">
                {(Number(finalJob.segment_cache_hit_rate ?? 0) * 100).toFixed(1)}%
              </div>
              <div className="text-[11px] text-console-muted">
                命中 {finalJob.segment_cache_hits ?? 0} · 未命中 {finalJob.segment_cache_misses ?? 0}
              </div>
            </div>
            <div className="rounded-lg border border-console-line bg-console-panel-2/40 px-3 py-2">
              <div className="text-console-muted">时间轴时长 / 渲染耗时</div>
              <div className="mt-0.5 text-lg font-semibold text-slate-100">
                {((finalJob.timeline_duration_ms ?? 0) / 1000).toFixed(1)}s /{" "}
                {((finalJob.duration_ms ?? 0) / 1000).toFixed(1)}s
              </div>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}

function JobProgress({
  job,
  progress,
  stageText,
}: {
  job: RenderJob;
  progress: number;
  stageText: string;
}) {
  const stageIndex = STAGE_ORDER.indexOf(job.stage);
  const pct = Math.max(0, Math.min(100, Number(job.progress ?? progress ?? 0)));
  const failed = job.status === "failed";
  const succeeded = job.status === "succeeded";
  return (
    <div className="mt-3 rounded-lg border border-console-line bg-console-panel-2/40 p-3">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex items-center gap-2">
          {failed ? (
            <XCircle className="h-4 w-4 text-red-400" />
          ) : succeeded ? (
            <CheckCircle2 className="h-4 w-4 text-emerald-400" />
          ) : (
            <Loader2 className="h-4 w-4 animate-spin text-indigo-300" />
          )}
          <span className="font-mono text-[11px] text-console-muted">job {job.job_id}</span>
          <span className="text-slate-200">{stageText || job.message || job.stage}</span>
        </div>
        <span className={(failed ? "text-red-300" : succeeded ? "text-emerald-300" : "text-indigo-200") + " font-mono"}>
          {job.status} · {pct.toFixed(0)}%
        </span>
      </div>
      <div className="h-2 w-full overflow-hidden rounded-full bg-black/40">
        <div
          className={
            "h-full rounded-full transition-all " +
            (failed ? "bg-red-500" : succeeded ? "bg-emerald-500" : "bg-indigo-500")
          }
          style={{ width: `${pct}%` }}
        />
      </div>
      <div className="mt-2 flex flex-wrap gap-1.5 text-[11px]">
        {STAGE_ORDER.map((stage, idx) => (
          <span
            key={stage}
            className={
              "rounded px-2 py-0.5 " +
              (succeeded || idx < stageIndex
                ? "bg-emerald-500/15 text-emerald-300"
                : idx === stageIndex
                  ? failed
                    ? "bg-red-500/15 text-red-300"
                    : "bg-indigo-500/20 text-indigo-200"
                  : "bg-white/5 text-console-muted")
            }
          >
            {idx + 1}. {STAGE_LABELS[stage]}
          </span>
        ))}
      </div>
      {failed && job.error && <div className="mt-2 text-xs text-red-300">错误：{job.error}</div>}
    </div>
  );
}

/**
 * 单个声道的 BGM 选择器：下拉选曲 + 旁侧小喇叭原地试听。
 */
function BgmSelect({
  label,
  value,
  items,
  onChange,
  onPreview,
}: {
  label: string;
  value: string;
  items: BgmItem[];
  onChange: (relpath: string) => void;
  onPreview: (item: BgmItem | undefined) => void;
}) {
  const selected = items.find((item) => item.relpath === value);
  return (
    <div className="rounded-lg border border-console-line bg-console-panel-2/40 p-3">
      <div className="mb-1.5 text-xs font-medium text-slate-200">{label}</div>
      <div className="flex items-center gap-2">
        <select
          className="console-input flex-1 text-sm"
          value={value}
          onChange={(event) => {
            onChange(event.target.value);
            onPreview(undefined);
          }}
        >
          <option value="">不使用 BGM</option>
          {items.map((item) => (
            <option key={item.relpath} value={item.relpath}>
              {item.filename}（{formatBytes(item.size_bytes)}）
            </option>
          ))}
        </select>
        <button
          type="button"
          title={selected ? `试听 ${selected.filename}` : "请先选择 BGM"}
          disabled={!selected}
          className="rounded-md border border-console-line p-2 text-console-muted hover:bg-white/5 hover:text-white disabled:opacity-40"
          onClick={() => onPreview(selected)}
        >
          <Volume2 className="h-3.5 w-3.5" />
        </button>
      </div>
      {items.length === 0 && (
        <div className="mt-1.5 text-[11px] text-console-muted">
          当前系列还没有 BGM 资产，请先点击右上角上传。
        </div>
      )}
    </div>
  );
}
