/**
 * 卡点 #2：精选译文对照 + 双轨拍子精校台 + 单句 TTS 试听。
 *
 * 左栏：仅展示被剧本引用到的精选格（focused_review_cards）。
 * 右栏：commentary（分析干声·靛蓝）与 clip_dialogue（戏剧切片·琥珀）双轨拍子列表。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  AudioLines,
  Clapperboard,
  Loader2,
  Mic,
  Play,
  RefreshCw,
  Save,
  Search,
  ShieldCheck,
  ShieldAlert,
  Sparkles,
  Users,
  Volume2,
} from "lucide-react";
import { ApiError, api } from "../api/client";
import type {
  ComplianceMetricResult,
  ComplianceReport,
  FocusedReviewCard,
  HitlStats,
  PreviewTtsRequest,
  PreviewTtsResponse,
  ProjectScript,
  ScriptBeat,
  ScriptResponse,
  SoundEffectId,
} from "../types/api";
import { EMOTION_LABELS, EMOTIONS, SOUND_EFFECTS } from "../types/api";

interface Props {
  seriesId: string;
  projectId: string;
  onChanged: () => void;
  onNavigateGate3?: () => void;
  /** 打开当前漫画的角色配音表（改完保存后可直接点单拍「试听 TTS」）。 */
  onOpenCharacters?: () => void;
}

/** narration_text 禁止内联控制标签：停顿 <#0.5#>、音效 [sfx:...] 等。 */
const CONTROL_TAG_RE = /<#[\d.]+#>|\[sfx:[^\]]+\]|<\/(?:emotion|tone|speed)>|<(?:emotion|tone|speed)[^>]*>/i;

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

function cloneScript(script: ProjectScript): ProjectScript {
  return JSON.parse(JSON.stringify(script)) as ProjectScript;
}

export default function Gate2ScriptReviewView({
  seriesId,
  projectId,
  onChanged,
  onNavigateGate3,
  onOpenCharacters,
}: Props) {
  const [resp, setResp] = useState<ScriptResponse | null>(null);
  const [script, setScript] = useState<ProjectScript | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [missing, setMissing] = useState<boolean>(false);
  const [generating, setGenerating] = useState<boolean>(false);
  const [saving, setSaving] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [notice, setNotice] = useState<string>("");
  const [selectedCardKey, setSelectedCardKey] = useState<string>("");
  const [onlySelectedCard, setOnlySelectedCard] = useState<boolean>(false);
  const [searchText, setSearchText] = useState<string>("");
  const [activeBeatId, setActiveBeatId] = useState<string>("");
  const [playingBeatId, setPlayingBeatId] = useState<string>("");
  const [previewingBeatId, setPreviewingBeatId] = useState<string>("");
  const [previews, setPreviews] = useState<Record<string, PreviewTtsResponse>>({});
  const [previewErrors, setPreviewErrors] = useState<Record<string, string>>({});
  const [dirty, setDirty] = useState<boolean>(false);
  const [showPreviewAudio, setShowPreviewAudio] = useState<boolean>(false);
  const beatRefs = useRef<Record<string, HTMLDivElement | null>>({});
  const audioRefs = useRef<Record<string, HTMLAudioElement | null>>({});

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    setNotice("");
    try {
      const data = await api.getScript(seriesId, projectId);
      setResp(data);
      setScript(cloneScript(data.script));
      setMissing(false);
      setDirty(false);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setResp(null);
        setScript(null);
        setMissing(true);
      } else {
        setError("加载双轨脚本失败：" + errorText(err));
      }
    } finally {
      setLoading(false);
    }
  }, [projectId, seriesId]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleGenerate = async () => {
    setGenerating(true);
    setError("");
    setNotice("");
    try {
      const data = await api.generateScript(seriesId, projectId);
      setResp(data);
      setScript(cloneScript(data.script));
      setMissing(false);
      setDirty(false);
      onChanged();
      setNotice("已生成双轨脚本，请逐拍精校后保存并复算合规。");
    } catch (err) {
      setError("生成双轨脚本失败：" + errorText(err));
    } finally {
      setGenerating(false);
    }
  };

  const patchBeat = (index: number, patch: Partial<ScriptBeat>) => {
    setScript((current) => {
      if (!current) return current;
      const beats = current.beats.map((beat, idx) => (idx === index ? { ...beat, ...patch } : beat));
      return { ...current, beats };
    });
    setDirty(true);
    setNotice("");
  };

  const patchVisual = (index: number, patch: Partial<ScriptBeat["visual"]>) => {
    setScript((current) => {
      if (!current) return current;
      const beats = current.beats.map((beat, idx) =>
        idx === index ? { ...beat, visual: { ...beat.visual, ...patch } } : beat,
      );
      return { ...current, beats };
    });
    setDirty(true);
    setNotice("");
  };

  const insertIntoTts = (beat: ScriptBeat, token: string) => {
    const next = beat.tts_text ? `${beat.tts_text}${token}` : token;
    patchBeat(
      script?.beats.indexOf(beat) ?? -1,
      { tts_text: next },
    );
  };

  const handleSave = async () => {
    if (!script) return;
    const badBeats = script.beats.filter((beat) => CONTROL_TAG_RE.test(beat.narration_text));
    if (badBeats.length > 0) {
      setError(
        `narration_text 严禁出现停顿/音效控制标签，请从第 ${badBeats[0].beat_id} 拍移除（这些标签只应放在 tts_text）。`,
      );
      return;
    }
    setSaving(true);
    setError("");
    try {
      const saved = await api.saveScript(seriesId, projectId, script);
      setResp(saved);
      setScript(cloneScript(saved.script));
      setDirty(false);
      setNotice(
        `已保存并复算合规：${saved.compliance_report.metrics.filter((m) => m.passed).length}/${saved.compliance_report.metrics.length} 项通过。`,
      );
      onChanged();
    } catch (err) {
      setError("保存脚本失败：" + errorText(err));
    } finally {
      setSaving(false);
    }
  };

  const handlePreview = async (beat: ScriptBeat, index: number) => {
    if (dirty) {
      // 试听使用保存后的后端状态；若拍子字段未保存先提示保存即可。
      setNotice("已修改未保存；试听优先使用当前输入内容，但请记得保存以复算合规。");
    }
    setPreviewingBeatId(beat.beat_id);
    setPreviewErrors((current) => ({ ...current, [beat.beat_id]: "" }));
    try {
      const payload: PreviewTtsRequest = {
        tts_text: beat.tts_text || beat.narration_text,
        speaker: beat.speaker,
        emotion: beat.emotion,
        emotion_instruction: beat.emotion_instruction,
        sound_effect: beat.sound_effect,
        speed: beat.speed,
      };
      const data = await api.previewTts(seriesId, projectId, beat.beat_id, payload);
      setPreviews((current) => ({ ...current, [beat.beat_id]: data }));
      setPlayingBeatId(beat.beat_id);
      setShowPreviewAudio(true);
      // 先更新 audio src 再 play：通过 next tick 播放
      setTimeout(() => {
        const el = audioRefs.current[beat.beat_id];
        if (el) {
          el.src = data.audio_url;
          void el.play().catch(() => {
            // 浏览器需要用户手势，忽略；保留可手动点击的播放器
          });
        }
      }, 0);
      void index;
    } catch (err) {
      setPreviewErrors((current) => ({
        ...current,
        [beat.beat_id]: "试听失败：" + errorText(err),
      }));
    } finally {
      setPreviewingBeatId("");
    }
  };

  const cards = resp?.focused_review_cards ?? [];
  const stats: HitlStats | null = resp?.hitl_stats ?? null;
  const compliance: ComplianceReport | null = resp?.compliance_report ?? null;
  const failedMetrics: ComplianceMetricResult[] = compliance
    ? compliance.metrics.filter((metric) => !metric.passed)
    : [];

  const visibleBeats = useMemo(() => {
    if (!script) return [] as ScriptBeat[];
    return script.beats.filter((beat) => {
      if (onlySelectedCard && selectedCardKey) {
        const card = cards.find((item) => item.panel_key === selectedCardKey);
        if (!card || !card.beat_ids.includes(beat.beat_id)) return false;
      }
      if (searchText.trim()) {
        const needle = searchText.trim().toLowerCase();
        const haystack = `${beat.beat_id} ${beat.speaker} ${beat.narration_text} ${beat.tts_text} ${beat.visual.card_headline} ${beat.visual.card_subtext} ${beat.visual.panel_keys.join(" ")}`.toLowerCase();
        if (!haystack.includes(needle)) return false;
      }
      return true;
    });
  }, [cards, onlySelectedCard, script, searchText, selectedCardKey]);

  const jumpToCardBeats = (card: FocusedReviewCard) => {
    setSelectedCardKey(card.panel_key);
    const firstBeatId = card.beat_ids[0];
    if (!firstBeatId || !script) return;
    const exists = script.beats.some((beat) => beat.beat_id === firstBeatId);
    if (!exists) return;
    setActiveBeatId(firstBeatId);
    if (!onlySelectedCard) {
      // 选中卡片后先高亮过滤按钮语义，滚动定位第一拍
    }
    setTimeout(() => {
      beatRefs.current[firstBeatId]?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 30);
  };

  if (loading) {
    return (
      <div className="console-panel flex min-h-[240px] items-center justify-center gap-2 text-sm text-console-muted">
        <Loader2 className="h-4 w-4 animate-spin" /> 正在加载双轨脚本…
      </div>
    );
  }

  if (missing || !script) {
    return (
      <div className="console-panel flex min-h-[320px] flex-col items-center justify-center gap-3 p-8 text-center">
        <Sparkles className="h-8 w-8 text-indigo-400" />
        <div className="text-sm font-medium">尚未生成双轨脚本</div>
        <p className="max-w-md text-xs text-console-muted">
          卡点 #1 签核后会生成「分析干声 + 戏剧切片」双轨脚本；也可以在这里手动补生成。
        </p>
        {error && <div className="text-sm text-red-300">{error}</div>}
        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={generating}
            className="flex items-center gap-2 rounded-md border border-console-line px-4 py-2 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-50"
            onClick={() => void load()}
          >
            <RefreshCw className="h-4 w-4" />
            重新加载
          </button>
          <button
            type="button"
            disabled={generating}
            className="flex items-center gap-2 rounded-md bg-indigo-500 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
            onClick={() => void handleGenerate()}
          >
            {generating ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
            {generating ? "生成中…" : "生成双轨脚本"}
          </button>
        </div>
      </div>
    );
  }

  const totalBeats = script.beats.length;
  const commentaryCount = script.beats.filter((beat) => beat.track === "commentary").length;
  const clipCount = script.beats.filter((beat) => beat.track === "clip_dialogue").length;

  return (
    <div className="space-y-4">
      {/* 顶部减负横幅 + 迷你红绿灯 */}
      <div className="console-panel p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-2 text-sm font-semibold">
              <Clapperboard className="h-4 w-4 text-indigo-400" />
              卡点 #2 精校台
            </div>
            <div className="mt-1 text-lg font-semibold text-white">
              本次仅需精校{" "}
              <span className="text-indigo-300">{stats?.selected_panel_count ?? 0}</span> 格 / 源话次共{" "}
              <span>{stats?.total_valid_panels ?? 0}</span> 格
              <span className="ml-2 rounded bg-emerald-500/15 px-2 py-0.5 text-xs text-emerald-300">
                已自动跳过 {Math.round((stats?.skip_ratio ?? 0) * 100)}%
              </span>
            </div>
          </div>
          <div className="flex items-center gap-2">
            {onOpenCharacters && (
              <button
                type="button"
                className="flex items-center gap-1.5 rounded-md border border-indigo-500/50 bg-indigo-500/10 px-3 py-2 text-sm text-indigo-100 hover:bg-indigo-500/20"
                onClick={onOpenCharacters}
                title="打开当前漫画的角色与配音表，配置角色音色后可直接单拍试听 TTS"
              >
                <Users className="h-4 w-4" />
                配置本漫角色音色
              </button>
            )}
            <button
              type="button"
              disabled={saving}
              className="flex items-center gap-1.5 rounded-md border border-console-line px-3 py-2 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-50"
              onClick={() => void load()}
              title="放弃未保存修改并重新加载"
            >
              <RefreshCw className="h-4 w-4" />
              重新加载
            </button>
            <button
              type="button"
              disabled={saving}
              className="flex items-center gap-1.5 rounded-md bg-indigo-500 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
              onClick={() => void handleSave()}
            >
              {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
              {saving ? "保存中…" : "保存全部修改并复算合规"}
            </button>
          </div>
        </div>

        {/* 5 项迷你红绿灯 */}
        {compliance && (
          <div className="mt-3 grid grid-cols-2 gap-2 md:grid-cols-5">
            {compliance.metrics.map((metric) => (
              <div
                key={metric.metric_id}
                className={
                  "rounded-lg border px-3 py-2 text-xs " +
                  (metric.passed
                    ? "border-emerald-500/30 bg-emerald-500/10"
                    : "border-red-500/40 bg-red-500/10")
                }
                title={metric.details}
              >
                <div className="flex items-center gap-1.5">
                  {metric.passed ? (
                    <ShieldCheck className="h-3.5 w-3.5 text-emerald-400" />
                  ) : (
                    <ShieldAlert className="h-3.5 w-3.5 text-red-400" />
                  )}
                  <span className={metric.passed ? "text-emerald-200" : "text-red-200"}>
                    {metric.label || metric.metric_id}
                  </span>
                </div>
                <div className="mt-1 font-mono text-[11px] text-console-muted">
                  实测 {String(metric.actual_value)} · 阈值 {metric.threshold_desc}
                </div>
              </div>
            ))}
          </div>
        )}

        {compliance && (
          <div className="mt-2 flex flex-wrap items-center gap-3 text-xs text-console-muted">
            <span>
              合规口径：{compliance.duration_source === "actual_tts" ? "实际 TTS 时长" : "估算时长"}
            </span>
            <span>引用去重格数 {compliance.quoted_panel_keys.length}</span>
            <span>源有效格数 {compliance.total_valid_source_panels}</span>
            {failedMetrics.length > 0 && (
              <span className="text-red-300">
                {failedMetrics.length} 项红灯：{failedMetrics.map((m) => m.label || m.metric_id).join("、")}
              </span>
            )}
            {compliance.manual_override && <span className="text-amber-300">已人工强制放行</span>}
          </div>
        )}

        {dirty && (
          <div className="mt-2 flex items-center gap-1.5 text-xs text-amber-300">
            <AlertTriangle className="h-3.5 w-3.5" />
            有未保存修改，合规报告仍为上次保存版本。
          </div>
        )}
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

      <div className="grid gap-4 xl:grid-cols-[minmax(320px,420px)_minmax(0,1fr)]">
        {/* 左栏：精选原画对照卡 */}
        <section className="console-panel flex max-h-[78vh] min-h-[420px] flex-col overflow-hidden">
          <div className="border-b border-console-line px-4 py-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold">
                精选原画对照卡（{cards.length} 格）
              </h3>
              {selectedCardKey && (
                <button
                  type="button"
                  className="rounded px-1.5 py-0.5 text-[11px] text-indigo-300 hover:bg-white/5"
                  onClick={() => setSelectedCardKey("")}
                >
                  取消筛选
                </button>
              )}
            </div>
            <p className="mt-1 text-[11px] text-console-muted">
              点击卡片筛选右侧引用该格的拍子；其余语料已在后台自动跳过。
            </p>
          </div>
          <div className="flex-1 space-y-3 overflow-y-auto px-3 py-3">
            {cards.length === 0 && (
              <div className="rounded-md border border-dashed border-console-line px-3 py-6 text-center text-xs text-console-muted">
                当前脚本没有引用原画格（纯卡片/标题段）。可在右侧直接精校拍子。
              </div>
            )}
            {cards.map((card) => {
              const isSelected = selectedCardKey === card.panel_key;
              return (
                <article
                  key={card.panel_key}
                  className={
                    "cursor-pointer overflow-hidden rounded-lg border transition " +
                    (isSelected
                      ? "border-indigo-500/70 bg-indigo-500/10"
                      : "border-console-line bg-console-panel-2/40 hover:border-slate-500/60")
                  }
                  onClick={() => jumpToCardBeats(card)}
                >
                  <div className="relative aspect-video w-full bg-black/40">
                    {card.image_url ? (
                      <img
                        src={card.image_url}
                        alt={card.panel_key}
                        className="h-full w-full object-contain"
                        loading="lazy"
                      />
                    ) : (
                      <div className="flex h-full w-full items-center justify-center text-xs text-console-muted">
                        无预览图
                      </div>
                    )}
                    <span className="absolute left-1.5 top-1.5 rounded bg-black/75 px-1.5 py-0.5 font-mono text-[11px] text-slate-200">
                      {card.panel_key}
                    </span>
                    <span className="absolute right-1.5 top-1.5 rounded bg-black/75 px-1.5 py-0.5 text-[11px] text-amber-300">
                      引用 {card.beat_ids.length} 拍
                    </span>
                  </div>
                  <div className="space-y-1.5 px-3 py-2">
                    {card.scene_summary && (
                      <div className="text-[11px] text-console-muted">画面：{card.scene_summary}</div>
                    )}
                    <div>
                      <div className="text-[10px] text-console-muted">外文原文</div>
                      <div className="whitespace-pre-wrap break-words text-xs text-slate-200">
                        {card.original_text || "（空）"}
                      </div>
                    </div>
                    <div>
                      <div className="text-[10px] text-console-muted">意译</div>
                      <div className="whitespace-pre-wrap break-words text-xs text-indigo-200">
                        {card.translated_text || "（空）"}
                      </div>
                    </div>
                    <div className="flex flex-wrap gap-1 pt-1">
                      {card.beat_ids.map((beatId) => (
                        <button
                          key={beatId}
                          type="button"
                          className="rounded bg-white/5 px-1.5 py-0.5 font-mono text-[10px] text-slate-300 hover:bg-indigo-500/20 hover:text-white"
                          onClick={(event) => {
                            event.stopPropagation();
                            setActiveBeatId(beatId);
                            setSelectedCardKey(card.panel_key);
                            setTimeout(() => {
                              beatRefs.current[beatId]?.scrollIntoView({ behavior: "smooth", block: "center" });
                            }, 30);
                          }}
                        >
                          {beatId}
                        </button>
                      ))}
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        </section>

        {/* 右栏：双轨拍子精校列表 */}
        <section className="console-panel flex max-h-[78vh] min-h-[420px] flex-col overflow-hidden">
          <div className="flex flex-wrap items-center gap-2 border-b border-console-line px-4 py-3">
            <h3 className="text-sm font-semibold">双轨拍子列表</h3>
            <span className="rounded bg-indigo-500/15 px-2 py-0.5 text-[11px] text-indigo-300">
              commentary {commentaryCount}
            </span>
            <span className="rounded bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-300">
              clip_dialogue {clipCount}
            </span>
            <span className="text-[11px] text-console-muted">共 {totalBeats} 拍</span>
            <div className="ml-auto flex items-center gap-2">
              {selectedCardKey && (
                <button
                  type="button"
                  className={
                    "rounded border px-2 py-1 text-[11px] transition " +
                    (onlySelectedCard
                      ? "border-indigo-500 bg-indigo-500/20 text-white"
                      : "border-console-line text-slate-300 hover:bg-white/5")
                  }
                  onClick={() => setOnlySelectedCard((v) => !v)}
                  title="仅显示引用选中精选格的拍子"
                >
                  {onlySelectedCard ? "仅看选中格引用拍" : "筛选选中格引用拍"}
                </button>
              )}
              <div className="relative">
                <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-console-muted" />
                <input
                  className="console-input w-44 py-1 pl-7 text-xs"
                  placeholder="搜索拍子 / 文案 / 角色"
                  value={searchText}
                  onChange={(event) => setSearchText(event.target.value)}
                />
              </div>
            </div>
          </div>

          <div className="flex-1 space-y-3 overflow-y-auto px-3 py-3">
            {visibleBeats.length === 0 && (
              <div className="rounded-md border border-dashed border-console-line px-3 py-8 text-center text-xs text-console-muted">
                没有匹配的拍子。
              </div>
            )}
            {visibleBeats.map((beat) => {
              const index = script.beats.findIndex((item) => item.beat_id === beat.beat_id);
              const isCommentary = beat.track === "commentary";
              const preview = previews[beat.beat_id];
              const narrationBad = CONTROL_TAG_RE.test(beat.narration_text);
              const isActive = activeBeatId === beat.beat_id;
              return (
                <div
                  key={beat.beat_id}
                  ref={(el) => {
                    beatRefs.current[beat.beat_id] = el;
                  }}
                  className={
                    "rounded-lg border bg-console-panel-2/30 p-3 transition " +
                    (isActive
                      ? "border-indigo-500/70 ring-1 ring-indigo-500/30"
                      : isCommentary
                        ? "border-indigo-500/35"
                        : "border-amber-500/35")
                  }
                  onClick={() => setActiveBeatId(beat.beat_id)}
                >
                  {/* 拍头 */}
                  <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
                    <span
                      className={
                        "rounded px-2 py-0.5 font-medium " +
                        (isCommentary
                          ? "bg-indigo-500/20 text-indigo-200"
                          : "bg-amber-500/20 text-amber-200")
                      }
                    >
                      {isCommentary ? "commentary 分析干声" : "clip_dialogue 戏剧切片"}
                    </span>
                    <span className="font-mono text-[11px] text-console-muted">{beat.beat_id}</span>
                    <span className="text-[11px] text-console-muted">约 {beat.estimated_duration_ms} ms</span>
                    <span
                      className={
                        "ml-auto rounded px-1.5 py-0.5 text-[11px] " +
                        (beat.visual.kind === "raw_panel"
                          ? "bg-slate-500/20 text-slate-300"
                          : "bg-emerald-500/15 text-emerald-300")
                      }
                    >
                      {beat.visual.kind} · 引用 {beat.visual.panel_keys.length} 格
                    </span>
                  </div>

                  {/* 轨道头部：speaker / emotion / speed */}
                  <div className="mb-2 grid gap-2 md:grid-cols-[1fr_1fr_1fr]">
                    <label className="block text-[11px] text-console-muted">
                      说话人 speaker
                      {isCommentary ? (
                        <input
                          className="console-input mt-0.5 w-full py-1 text-xs"
                          value={beat.speaker}
                          onChange={(event) => patchBeat(index, { speaker: event.target.value })}
                          placeholder="旁白 / 角色名"
                        />
                      ) : (
                        <>
                          <input
                            className="console-input mt-0.5 w-full py-1 text-xs"
                            value={beat.speaker}
                            list={`speaker-options-${beat.beat_id}`}
                            onChange={(event) => patchBeat(index, { speaker: event.target.value })}
                          />
                          <datalist id={`speaker-options-${beat.beat_id}`}>
                            {cards.map((card) => (
                              <option key={card.panel_key} value={card.panel_key} />
                            ))}
                          </datalist>
                        </>
                      )}
                    </label>
                    <label className="block text-[11px] text-console-muted">
                      情绪 emotion（MiniMax 8 情绪）
                      <select
                        className="console-input mt-0.5 w-full py-1 text-xs"
                        value={beat.emotion}
                        onChange={(event) =>
                          patchBeat(index, { emotion: event.target.value as ScriptBeat["emotion"] })
                        }
                      >
                        {EMOTIONS.map((emotion) => (
                          <option key={emotion} value={emotion}>
                            {EMOTION_LABELS[emotion]}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="block text-[11px] text-console-muted">
                      语速 speed：{beat.speed.toFixed(2)}×
                      <input
                        className="mt-1 w-full accent-indigo-500"
                        type="range"
                        min={0.7}
                        max={1.4}
                        step={0.05}
                        value={beat.speed}
                        onChange={(event) => patchBeat(index, { speed: Number(event.target.value) })}
                      />
                    </label>
                  </div>

                  {/* narration_text */}
                  <div className="mb-2">
                    <div className="mb-0.5 flex items-center justify-between">
                      <label className="text-[11px] font-medium text-console-muted">
                        narration_text（屏幕字幕，必须干净）
                      </label>
                      {narrationBad && (
                        <span className="flex items-center gap-1 text-[11px] text-red-400">
                          <AlertTriangle className="h-3 w-3" />
                          检测到控制标签，禁止保存
                        </span>
                      )}
                    </div>
                    <textarea
                      className={
                        "console-input h-20 w-full py-1.5 text-xs leading-relaxed " +
                        (narrationBad ? "border-red-500/70" : "")
                      }
                      value={beat.narration_text}
                      onChange={(event) => patchBeat(index, { narration_text: event.target.value })}
                    />
                  </div>

                  {/* tts_text */}
                  <div className="mb-2">
                    <div className="mb-0.5 flex flex-wrap items-center justify-between gap-1">
                      <label className="text-[11px] font-medium text-console-muted">
                        tts_text（送 TTS，可含停顿与音效锚点）
                      </label>
                      <div className="flex flex-wrap items-center gap-1">
                        {["<#0.4#>", "<#0.8#>", "[sfx:whoosh]", "[sfx:punch]", "[sfx:heartbeat]"].map((token) => (
                          <button
                            key={token}
                            type="button"
                            className="rounded border border-console-line px-1.5 py-0.5 font-mono text-[10px] text-slate-300 hover:bg-white/5"
                            onClick={() => insertIntoTts(beat, token)}
                          >
                            +{token}
                          </button>
                        ))}
                        <select
                          className="console-input py-0.5 text-[11px]"
                          value={beat.sound_effect}
                          onChange={(event) =>
                            patchBeat(index, { sound_effect: event.target.value as SoundEffectId })
                          }
                        >
                          {SOUND_EFFECTS.map((effect) => (
                            <option key={effect} value={effect}>
                              {effect === "" ? "无音效" : `音效 ${effect}`}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                    <textarea
                      className="console-input h-16 w-full py-1.5 text-xs leading-relaxed"
                      value={beat.tts_text}
                      onChange={(event) => patchBeat(index, { tts_text: event.target.value })}
                    />
                  </div>

                  {/* 视觉指令 */}
                  <div className="mb-2 grid gap-2 md:grid-cols-2">
                    <label className="block text-[11px] text-console-muted">
                      视觉卡标题 card_headline
                      <input
                        className="console-input mt-0.5 w-full py-1 text-xs"
                        value={beat.visual.card_headline}
                        onChange={(event) => patchVisual(index, { card_headline: event.target.value })}
                      />
                    </label>
                    <label className="block text-[11px] text-console-muted">
                      视觉卡副标题 card_subtext
                      <input
                        className="console-input mt-0.5 w-full py-1 text-xs"
                        value={beat.visual.card_subtext}
                        onChange={(event) => patchVisual(index, { card_subtext: event.target.value })}
                      />
                    </label>
                  </div>

                  {/* 试听 */}
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      disabled={previewingBeatId === beat.beat_id}
                      className="flex items-center gap-1.5 rounded-md border border-indigo-500/50 bg-indigo-500/10 px-2.5 py-1.5 text-xs text-indigo-200 hover:bg-indigo-500/20 disabled:opacity-50"
                      onClick={(event) => {
                        event.stopPropagation();
                        void handlePreview(beat, index);
                      }}
                    >
                      {previewingBeatId === beat.beat_id ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <Play className="h-3.5 w-3.5" />
                      )}
                      {previewingBeatId === beat.beat_id ? "合成试听中…" : "试听本句 TTS"}
                    </button>
                    {preview && (
                      <>
                        <span className="flex items-center gap-1 rounded bg-white/5 px-2 py-1 text-[11px] text-slate-200">
                          <AudioLines className="h-3.5 w-3.5" />
                          {preview.duration_ms} ms
                          <span className="text-console-muted">· voice {preview.voice_id}</span>
                          <span
                            className={
                              "ml-1 rounded px-1.5 py-0.5 text-[10px] " +
                              (preview.cache_hit
                                ? "bg-emerald-500/15 text-emerald-300"
                                : "bg-amber-500/15 text-amber-300")
                            }
                          >
                            {preview.cache_hit ? "缓存命中" : "新合成"}
                          </span>
                        </span>
                        <audio
                          ref={(el) => {
                            audioRefs.current[beat.beat_id] = el;
                          }}
                          controls
                          preload="none"
                          className="h-8 w-56"
                          src={preview.audio_url}
                        />
                        {playingBeatId === beat.beat_id && (
                          <span className="flex items-center gap-1 text-[11px] text-emerald-300">
                            <Volume2 className="h-3.5 w-3.5" /> 就绪
                          </span>
                        )}
                      </>
                    )}
                    {previewErrors[beat.beat_id] && (
                      <span className="text-[11px] text-red-300">{previewErrors[beat.beat_id]}</span>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </section>
      </div>

      {/* 底部操作提示 */}
      <div className="console-panel flex flex-wrap items-center justify-between gap-2 px-4 py-3 text-xs text-console-muted">
        <span className="flex items-center gap-1.5">
          <Mic className="h-3.5 w-3.5" />
          每拍内置试听，确认旁白与切片听感反差后再进入卡点 #3。
        </span>
        {onNavigateGate3 && (
          <button
            type="button"
            className="flex items-center gap-1.5 rounded-md border border-emerald-500/40 px-3 py-1.5 text-sm text-emerald-300 hover:bg-emerald-500/10"
            onClick={async () => {
              if (dirty) {
                setError("请先保存全部修改并复算合规，再进入卡点 #3。");
                return;
              }
              onNavigateGate3();
            }}
          >
            <ShieldCheck className="h-4 w-4" />
            前往卡点 #3 合规与导出
          </button>
        )}
      </div>

      {showPreviewAudio && (
        <div className="fixed bottom-4 right-4 z-40 rounded-md border border-console-line bg-[#0d1320] px-3 py-2 text-xs text-console-muted shadow-xl">
          试听已调起；如被浏览器拦截，请点击拍内音频播放器。
          <button
            type="button"
            className="ml-2 text-slate-300 hover:text-white"
            onClick={() => setShowPreviewAudio(false)}
          >
            关闭
          </button>
        </div>
      )}
    </div>
  );
}
