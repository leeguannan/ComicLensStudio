/**
 * 卡点 #1：选题编辑器。
 * 未生成时「一键生成跨话选题计划」；已生成后编辑标题 / 论点 / 高光切片 / 拆解维度，
 * 保存草稿或签核通过并生成双轨脚本。
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  CheckCircle2,
  ChevronRight,
  FileText,
  Loader2,
  Plus,
  Save,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { ApiError, api } from "../api/client";
import type {
  EditorialPlan,
  HighlightClipRange,
  PlanResponse,
} from "../types/api";

interface Props {
  seriesId: string;
  projectId: string;
  onChanged: () => void;
  onNavigateGate2?: () => void;
}

const MAX_CLIP_PANELS = 6;
const PANEL_KEY_RE = /^ep\d{3}:p_\d{3}$/;

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

function clonePlan(plan: EditorialPlan): EditorialPlan {
  return JSON.parse(JSON.stringify(plan)) as EditorialPlan;
}

function validatePlan(plan: EditorialPlan): string | null {
  if (!plan.core_thesis.trim()) return "核心评析论点不能为空";
  if (plan.title_candidates.length < 3 || plan.title_candidates.length > 5)
    return "备选标题必须为 3–5 个";
  if (plan.title_candidates.some((title) => !title.trim())) return "备选标题不能为空";
  if (!plan.opening_hook.trim()) return "开篇 15 秒倒叙钩子不能为空";
  if (plan.highlight_clips.length < 1 || plan.highlight_clips.length > 4)
    return "高光切片必须为 1–4 个";
  for (const clip of plan.highlight_clips) {
    if (!clip.title.trim()) return "切片标题不能为空";
    if (!clip.explosion_reason.trim()) return "切片爆发原因不能为空";
    if (clip.panel_keys.length < 1) return "每个切片至少保留 1 格";
    if (clip.panel_keys.length > MAX_CLIP_PANELS) return "单个切片最多引用 6 格";
    if (clip.panel_keys.some((key) => !PANEL_KEY_RE.test(key))) return "切片 panel_key 格式非法";
  }
  if (plan.analysis_dimensions.length < 2 || plan.analysis_dimensions.length > 5)
    return "深度拆解维度必须为 2–5 个";
  if (plan.analysis_dimensions.some((dim) => !dim.heading.trim() || !dim.thesis.trim()))
    return "拆解维度的标题与论点不能为空";
  return null;
}

export default function Gate1PlanView({ seriesId, projectId, onChanged, onNavigateGate2 }: Props) {
  const [planResp, setPlanResp] = useState<PlanResponse | null>(null);
  const [plan, setPlan] = useState<EditorialPlan | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [missing, setMissing] = useState<boolean>(false);
  const [generating, setGenerating] = useState<boolean>(false);
  const [saving, setSaving] = useState<string>("");
  const [approving, setApproving] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [notice, setNotice] = useState<string>("");
  const [customTitleMode, setCustomTitleMode] = useState<boolean>(false);
  const [customTitle, setCustomTitle] = useState<string>("");
  const [newPanelKey, setNewPanelKey] = useState<Record<string, string>>({});

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    setNotice("");
    try {
      const resp = await api.getPlan(seriesId, projectId);
      setPlanResp(resp);
      setPlan(clonePlan(resp.editorial_plan));
      setMissing(false);
      const candidates = resp.editorial_plan.title_candidates;
      setCustomTitleMode(
        Boolean(
          resp.editorial_plan.selected_title &&
            !candidates.includes(resp.editorial_plan.selected_title),
        ),
      );
      setCustomTitle("");
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setMissing(true);
        setPlanResp(null);
        setPlan(null);
      } else {
        setError("加载编辑策划失败：" + errorText(err));
      }
    } finally {
      setLoading(false);
    }
  }, [projectId, seriesId]);

  useEffect(() => {
    void load();
  }, [load]);

  const patchPlan = (patch: Partial<EditorialPlan>) => {
    setPlan((current) => (current ? { ...current, ...patch } : current));
    setNotice("");
  };

  const patchClip = (index: number, patch: Partial<HighlightClipRange>) => {
    if (!plan) return;
    const highlight_clips = plan.highlight_clips.map((clip, idx) =>
      idx === index ? { ...clip, ...patch } : clip,
    );
    setPlan({ ...plan, highlight_clips });
    setNotice("");
  };

  const handleGenerate = async () => {
    setGenerating(true);
    setError("");
    setNotice("");
    try {
      const resp = await api.generatePlan(seriesId, projectId);
      setPlanResp(resp);
      setPlan(clonePlan(resp.editorial_plan));
      setMissing(false);
      onChanged();
      setNotice("已生成跨话选题策划草案，请逐项审核后签核。");
    } catch (err) {
      setError("生成选题策划失败：" + errorText(err));
    } finally {
      setGenerating(false);
    }
  };

  const persistDraft = async (): Promise<PlanResponse | null> => {
    if (!plan) return null;
    const problem = validatePlan(plan);
    if (problem) {
      setError(problem);
      return null;
    }
    const payload: EditorialPlan = {
      ...clonePlan(plan),
      project_id: projectId,
      selected_title:
        customTitleMode || customTitle.trim() ? customTitle.trim() || plan.selected_title : plan.selected_title,
    };
    const resp = await api.savePlan(seriesId, projectId, payload);
    setPlanResp(resp);
    setPlan(clonePlan(resp.editorial_plan));
    setError("");
    return resp;
  };

  const handleSaveDraft = async () => {
    setSaving("draft");
    setError("");
    try {
      const resp = await persistDraft();
      if (resp) {
        setNotice("草稿已保存。");
        onChanged();
      }
    } catch (err) {
      setError("保存草稿失败：" + errorText(err));
    } finally {
      setSaving("");
    }
  };

  const handleApproveAndGenerate = async () => {
    setApproving(true);
    setError("");
    setNotice("");
    try {
      const resp = await persistDraft();
      if (!resp) return;
      const title = (customTitleMode ? customTitle.trim() : resp.editorial_plan.selected_title).trim();
      const firstCandidate = resp.editorial_plan.title_candidates[0] ?? "";
      const finalTitle = title || firstCandidate || resp.editorial_plan.core_thesis.slice(0, 24);
      const approved = await api.approvePlan(seriesId, projectId, {
        selected_title: finalTitle,
        human_notes: resp.editorial_plan.human_notes,
      });
      setPlanResp(approved);
      setPlan(clonePlan(approved.editorial_plan));
      setNotice("卡点 #1 已签核。正在生成双轨脚本…");
      onChanged();
      const scriptResp = await api.generateScript(seriesId, projectId);
      setNotice(
        `双轨脚本已生成：${scriptResp.script.beats.length} 拍，` +
          `合规 ${scriptResp.compliance_report.metrics.filter((m) => m.passed).length}/${scriptResp.compliance_report.metrics.length}。`,
      );
      onChanged();
      onNavigateGate2?.();
    } catch (err) {
      setError("签核 / 生成双轨脚本失败：" + errorText(err));
    } finally {
      setApproving(false);
    }
  };

  const totalPanels = useMemo(() => {
    if (!plan) return 0;
    const keys = new Set<string>();
    for (const clip of plan.highlight_clips) for (const key of clip.panel_keys) keys.add(key);
    return keys.size;
  }, [plan]);

  if (loading) {
    return (
      <div className="console-panel flex min-h-[240px] items-center justify-center gap-2 text-sm text-console-muted">
        <Loader2 className="h-4 w-4 animate-spin" /> 正在加载选题策划…
      </div>
    );
  }

  if (missing || !plan) {
    return (
      <div className="console-panel flex min-h-[320px] flex-col items-center justify-center gap-3 p-8 text-center">
        <Sparkles className="h-8 w-8 text-indigo-400" />
        <div className="text-sm font-medium">尚未生成跨话选题策划</div>
        <p className="max-w-md text-xs text-console-muted">
          AI 只输出草案：核心论点、候选标题、高光切片与拆解维度，全部需要你在本卡点签核后才会进入编剧阶段。
        </p>
        {error && <div className="text-sm text-red-300">{error}</div>}
        <button
          type="button"
          disabled={generating}
          className="flex items-center gap-2 rounded-md bg-indigo-500 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
          onClick={() => void handleGenerate()}
        >
          {generating ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
          {generating ? "生成中…" : "一键生成跨话选题计划"}
        </button>
      </div>
    );
  }

  const approved = plan.approved;
  const selectedInCandidates = plan.title_candidates.includes(plan.selected_title);

  return (
    <div className="space-y-4 pb-24">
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

      {/* 顶部状态条 */}
      <div className="console-panel flex flex-wrap items-center justify-between gap-2 px-4 py-3">
        <div className="flex items-center gap-2 text-sm">
          {approved ? (
            <>
              <CheckCircle2 className="h-4 w-4 text-emerald-400" />
              <span className="text-emerald-300">已签核</span>
              {plan.approved_at && (
                <span className="text-xs text-console-muted">签核时间 {plan.approved_at}</span>
              )}
            </>
          ) : (
            <>
              <FileText className="h-4 w-4 text-amber-400" />
              <span className="text-amber-300">草案待签核</span>
            </>
          )}
        </div>
        <div className="flex items-center gap-3 text-xs text-console-muted">
          <span>项目 {projectId}</span>
          <span>引用去重格数 {totalPanels}</span>
          <span>源有效格 {planResp?.total_valid_panels ?? 0}</span>
        </div>
      </div>

      {/* 标题选择 */}
      <section className="console-panel p-4">
        <h3 className="mb-1 text-sm font-semibold">成片标题</h3>
        <p className="mb-3 text-xs text-console-muted">从 AI 备选标题中单选，或输入自定义标题（签核时生效）。</p>
        <div className="grid gap-2 md:grid-cols-3">
          {plan.title_candidates.map((title, index) => {
            const active = !customTitleMode && plan.selected_title === title;
            return (
              <button
                key={`${title}-${index}`}
                type="button"
                onClick={() => {
                  setCustomTitleMode(false);
                  setCustomTitle("");
                  patchPlan({ selected_title: title });
                }}
                className={
                  "rounded-lg border px-3 py-2 text-left text-sm transition " +
                  (active
                    ? "border-indigo-500 bg-indigo-500/15 text-white"
                    : "border-console-line bg-console-panel-2/40 text-slate-300 hover:border-slate-500/60")
                }
              >
                <div className="mb-1 text-[10px] text-console-muted">备选标题 {index + 1}</div>
                <div className="leading-snug">{title}</div>
              </button>
            );
          })}
        </div>
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <button
            type="button"
            className={
              "rounded-md border px-2.5 py-1.5 text-xs transition " +
              (customTitleMode
                ? "border-indigo-500 bg-indigo-500/15 text-white"
                : "border-console-line text-slate-300 hover:bg-white/5")
            }
            onClick={() => {
              setCustomTitleMode(true);
              setCustomTitle(
                plan.selected_title && !plan.title_candidates.includes(plan.selected_title)
                  ? plan.selected_title
                  : "",
              );
            }}
          >
            使用自定义标题
          </button>
          <input
            className="console-input min-w-[260px] flex-1"
            placeholder="自定义成片标题"
            value={customTitle}
            disabled={!customTitleMode}
            onChange={(event) => {
              setCustomTitle(event.target.value);
              setNotice("");
            }}
          />
          {!customTitleMode && selectedInCandidates && plan.selected_title && (
            <span className="text-xs text-console-muted">当前选中：{plan.selected_title}</span>
          )}
        </div>
      </section>

      {/* 核心论点 + 开篇钩子 */}
      <section className="console-panel grid gap-4 p-4 md:grid-cols-2">
        <div>
          <label className="mb-1 block text-sm font-semibold">核心评析论点</label>
          <textarea
            className="console-input h-28 w-full leading-relaxed"
            value={plan.core_thesis}
            onChange={(event) => patchPlan({ core_thesis: event.target.value })}
          />
        </div>
        <div>
          <label className="mb-1 block text-sm font-semibold">开篇 15 秒倒叙钩子</label>
          <textarea
            className="console-input h-28 w-full leading-relaxed"
            value={plan.opening_hook}
            onChange={(event) => patchPlan({ opening_hook: event.target.value })}
          />
          <div className="mt-2 text-xs text-console-muted">
            钩子引用格：
            {plan.opening_hook_panel_keys.length === 0 && <span>未指定</span>}
            {plan.opening_hook_panel_keys.map((key) => (
              <span
                key={key}
                className="ml-1 rounded bg-white/5 px-1.5 py-0.5 font-mono text-[11px]"
              >
                {key}
              </span>
            ))}
          </div>
        </div>
      </section>

      {/* 高光切片 */}
      <section className="console-panel p-4">
        <div className="mb-3 flex items-center justify-between">
          <div>
            <h3 className="text-sm font-semibold">名场面高光切片（1–4 个）</h3>
            <p className="text-xs text-console-muted">
              每个切片引用 1–6 格；可删减 / 微调 panel_keys，起止格自动同步。
            </p>
          </div>
        </div>
        <div className="space-y-3">
          {plan.highlight_clips.map((clip, index) => (
            <div key={clip.clip_id || index} className="rounded-lg border border-console-line bg-console-panel-2/40 p-3">
              <div className="mb-2 flex items-center justify-between gap-2">
                <div className="flex flex-1 items-center gap-2">
                  <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] text-amber-300">
                    切片 {index + 1}
                  </span>
                  <input
                    className="console-input flex-1"
                    value={clip.title}
                    onChange={(event) => patchClip(index, { title: event.target.value })}
                    placeholder="切片标题"
                  />
                </div>
                {plan.highlight_clips.length > 1 && (
                  <button
                    type="button"
                    className="rounded p-1 text-console-muted hover:bg-red-500/10 hover:text-red-400"
                    onClick={() => patchPlan({ highlight_clips: plan.highlight_clips.filter((_, i) => i !== index) })}
                    title="删除切片"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                )}
              </div>

              <div className="mb-2 flex items-center gap-2 text-xs text-console-muted">
                <span>起止：</span>
                <code className="rounded bg-black/30 px-1.5 py-0.5 font-mono text-[11px]">
                  {clip.panel_keys[0] ?? "—"}
                </code>
                <ChevronRight className="h-3 w-3" />
                <code className="rounded bg-black/30 px-1.5 py-0.5 font-mono text-[11px]">
                  {clip.panel_keys[clip.panel_keys.length - 1] ?? "—"}
                </code>
                <span className="ml-auto">{clip.panel_keys.length}/{MAX_CLIP_PANELS} 格</span>
              </div>

              <div className="mb-3 flex flex-wrap gap-2">
                {clip.panel_keys.map((key, panelIdx) => {
                  const thumb = planResp?.panel_thumbnails[key];
                  return (
                    <div
                      key={`${key}-${panelIdx}`}
                      className="group relative w-20 overflow-hidden rounded border border-console-line bg-black/30"
                    >
                      {thumb ? (
                        <img
                          src={thumb}
                          alt={key}
                          className="h-24 w-full object-cover"
                          loading="lazy"
                        />
                      ) : (
                        <div className="flex h-24 w-full items-center justify-center px-1 text-center text-[10px] text-console-muted">
                          无缩略图
                        </div>
                      )}
                      <div className="truncate bg-black/60 px-1 py-0.5 font-mono text-[10px] text-slate-300">
                        {key}
                      </div>
                      {clip.panel_keys.length > 1 && (
                        <button
                          type="button"
                          className="absolute right-0.5 top-0.5 rounded-full bg-black/70 p-0.5 text-slate-300 opacity-0 transition hover:text-red-400 group-hover:opacity-100"
                          onClick={() =>
                            patchClip(index, {
                              panel_keys: clip.panel_keys.filter((_, i) => i !== panelIdx),
                            })
                          }
                          title="删除该格"
                        >
                          <X className="h-3 w-3" />
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>

              {clip.panel_keys.length < MAX_CLIP_PANELS && (
                <div className="mb-2 flex items-center gap-2">
                  <input
                    className="console-input flex-1 font-mono text-xs"
                    placeholder="追加 panel_key，如 ep001:p_003"
                    value={newPanelKey[clip.clip_id] ?? ""}
                    onChange={(event) =>
                      setNewPanelKey((current) => ({ ...current, [clip.clip_id]: event.target.value }))
                    }
                  />
                  <button
                    type="button"
                    className="flex items-center gap-1 rounded border border-console-line px-2 py-1.5 text-xs hover:bg-white/5"
                    onClick={() => {
                      const raw = (newPanelKey[clip.clip_id] ?? "").trim();
                      if (!PANEL_KEY_RE.test(raw)) {
                        setError("panel_key 格式应为 epNNN:p_MMM");
                        return;
                      }
                      if (clip.panel_keys.includes(raw)) {
                        setError("该切片已包含此 panel_key");
                        return;
                      }
                      patchClip(index, { panel_keys: [...clip.panel_keys, raw] });
                      setNewPanelKey((current) => ({ ...current, [clip.clip_id]: "" }));
                      setError("");
                    }}
                  >
                    <Plus className="h-3.5 w-3.5" />
                    追加格
                  </button>
                </div>
              )}

              <div className="grid gap-2 md:grid-cols-[1fr_180px]">
                <div>
                  <label className="mb-0.5 block text-[11px] text-console-muted">爆发原因</label>
                  <textarea
                    className="console-input h-16 w-full text-xs"
                    value={clip.explosion_reason}
                    onChange={(event) => patchClip(index, { explosion_reason: event.target.value })}
                  />
                </div>
                <div>
                  <label className="mb-0.5 block text-[11px] text-console-muted">建议 BGM 情绪</label>
                  <select
                    className="console-input w-full"
                    value={clip.suggested_bgm_mood}
                    onChange={(event) =>
                      patchClip(index, {
                        suggested_bgm_mood: event.target.value as HighlightClipRange["suggested_bgm_mood"],
                      })
                    }
                  >
                    <option value="tension">tension 悬疑</option>
                    <option value="action">action 燃/动作</option>
                    <option value="emotional">emotional 情感</option>
                    <option value="epic">epic 史诗</option>
                  </select>
                </div>
              </div>
            </div>
          ))}
        </div>
      </section>

      {/* 深度拆解维度 */}
      <section className="console-panel p-4">
        <div className="mb-3 flex items-center justify-between">
          <div>
            <h3 className="text-sm font-semibold">深度拆解维度（2–5 个）</h3>
            <p className="text-xs text-console-muted">每个维度包含标题、论点与证据格（逗号分隔 panel_key）。</p>
          </div>
          {plan.analysis_dimensions.length < 5 && (
            <button
              type="button"
              className="flex items-center gap-1 rounded border border-console-line px-2 py-1 text-xs hover:bg-white/5"
              onClick={() => {
                const next = plan.analysis_dimensions.length + 1;
                patchPlan({
                  analysis_dimensions: [
                    ...plan.analysis_dimensions,
                    { dim_id: `dim_${String(next).padStart(2, "0")}`, heading: "", thesis: "", evidence_panel_keys: [] },
                  ],
                });
              }}
            >
              <Plus className="h-3.5 w-3.5" />
              添加维度
            </button>
          )}
        </div>
        <div className="space-y-2">
          {plan.analysis_dimensions.map((dim, index) => (
            <div key={`${dim.dim_id}-${index}`} className="rounded-lg border border-console-line bg-console-panel-2/40 p-3">
              <div className="mb-2 flex items-center gap-2">
                <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 text-[11px] text-indigo-300">
                  维度 {index + 1}
                </span>
                <input
                  className="console-input flex-1"
                  placeholder="维度标题"
                  value={dim.heading}
                  onChange={(event) =>
                    patchPlan({
                      analysis_dimensions: plan.analysis_dimensions.map((item, idx) =>
                        idx === index ? { ...item, heading: event.target.value } : item,
                      ),
                    })
                  }
                />
                {plan.analysis_dimensions.length > 2 && (
                  <button
                    type="button"
                    className="rounded p-1 text-console-muted hover:bg-red-500/10 hover:text-red-400"
                    onClick={() =>
                      patchPlan({ analysis_dimensions: plan.analysis_dimensions.filter((_, i) => i !== index) })
                    }
                    title="删除维度"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                )}
              </div>
              <textarea
                className="console-input mb-2 h-16 w-full text-xs"
                placeholder="核心论点"
                value={dim.thesis}
                onChange={(event) =>
                  patchPlan({
                    analysis_dimensions: plan.analysis_dimensions.map((item, idx) =>
                      idx === index ? { ...item, thesis: event.target.value } : item,
                    ),
                  })
                }
              />
              <div className="flex items-center gap-2">
                <label className="shrink-0 text-[11px] text-console-muted">证据格</label>
                <input
                  className="console-input flex-1 font-mono text-xs"
                  placeholder="ep001:p_009, ep002:p_004"
                  value={dim.evidence_panel_keys.join(", ")}
                  onChange={(event) =>
                    patchPlan({
                      analysis_dimensions: plan.analysis_dimensions.map((item, idx) =>
                        idx === index
                          ? {
                              ...item,
                              evidence_panel_keys: event.target.value
                                .split(/[,，\s]+/)
                                .map((key) => key.trim())
                                .filter(Boolean),
                            }
                          : item,
                      ),
                    })
                  }
                />
              </div>
            </div>
          ))}
        </div>
      </section>

      {/* human_notes */}
      <section className="console-panel p-4">
        <label className="mb-1 block text-sm font-semibold">人工吐槽 / 对比观点补充（human_notes）</label>
        <textarea
          className="console-input h-20 w-full"
          placeholder="将注入双轨编剧 Prompt，例如：保留走廊摊牌的 2 格，强调母亲遗物反转。"
          value={plan.human_notes}
          onChange={(event) => patchPlan({ human_notes: event.target.value })}
        />
      </section>

      {/* 底部操作栏 */}
      <div className="fixed bottom-0 right-0 left-64 z-30 border-t border-console-line bg-[#0d1320]/95 px-5 py-3 backdrop-blur">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-xs text-console-muted">
            {approved
              ? "已签核的策划可直接去卡点 #2 精校；修改内容保存后会撤销签核态。"
              : "保存草稿不会签核；签核后立即生成双轨脚本并进入卡点 #2。"}
          </div>
          <div className="flex items-center gap-2">
            {approved && onNavigateGate2 && (
              <button
                type="button"
                className="rounded-md border border-emerald-500/40 px-3 py-2 text-sm text-emerald-300 hover:bg-emerald-500/10"
                onClick={onNavigateGate2}
              >
                前往卡点 #2 精校
              </button>
            )}
            <button
              type="button"
              disabled={saving !== "" || approving}
              className="flex items-center gap-1.5 rounded-md border border-console-line px-3 py-2 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-50"
              onClick={() => void handleSaveDraft()}
            >
              {saving === "draft" ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
              保存草稿
            </button>
            <button
              type="button"
              disabled={approving || saving !== ""}
              className="flex items-center gap-1.5 rounded-md bg-indigo-500 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
              onClick={() => void handleApproveAndGenerate()}
            >
              {approving ? <Loader2 className="h-4 w-4 animate-spin" /> : <CheckCircle2 className="h-4 w-4" />}
              {approving ? "签核并生成中…" : approved ? "重新签核并通过并生成双轨脚本" : "签核通过并生成双轨脚本"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
