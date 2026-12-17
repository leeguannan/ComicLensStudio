/**
 * 轻量角色音色注册表弹窗：编辑全局角色名、别名、性别、MiniMax voice_id 与多音字读音。
 */

import { useCallback, useEffect, useState } from "react";
import {
  Loader2,
  Play,
  Plus,
  RotateCcw,
  Save,
  Sparkles,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { ApiError, api } from "../api/client";
import type {
  CharacterRegistry,
  CharacterVoiceEntry,
  DiscoveredCharacter,
  Gender,
  VoiceOption,
  VoicesResponse,
} from "../types/api";

interface Props {
  seriesId: string;
  seriesTitle?: string;
  open: boolean;
  onClose: () => void;
  onSaved?: (registry: CharacterRegistry) => void;
}

function emptyRegistry(seriesId: string): CharacterRegistry {
  return {
    schema_version: "1.0",
    series_id: seriesId,
    narrator_voice_id: "Chinese (Mandarin)_Radio_Host",
    characters: [],
    pronunciation_overrides: {},
  };
}

function emptyCharacter(): CharacterVoiceEntry {
  return {
    character_id: "",
    canonical_name: "",
    aliases: [],
    gender: "unknown",
    visual_notes: "",
    voice_id: "",
    default_speed: 1.0,
    default_pitch: 0,
  };
}

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

function voiceOptionLabel(voiceId: string, voices: VoicesResponse | null): string {
  if (!voices) return voiceId || "未选择音色";
  const found = voices.voices.find((item) => item.voice_id === voiceId);
  return found ? voiceSelectOptionLabel(found) : voiceId ? `自定义：${voiceId}` : "未选择音色";
}

/** 旁白判定：后端按 category 分类，旧后端仅提供 recommended_for_narrator，一并兼容。 */
function isNarratorVoice(item: VoiceOption): boolean {
  return item.category === "narrator" || item.recommended_for_narrator;
}

function voiceGenderLabel(gender: VoiceOption["gender"]): string {
  if (gender === "male") return "男";
  if (gender === "female") return "女";
  return "未知";
}

/** 下拉 option 统一文案：主播名 + 风格词 + 性别。 */
function voiceSelectOptionLabel(item: VoiceOption): string {
  const style = item.style ? ` · ${item.style}` : "";
  return `${item.label}${style}（${voiceGenderLabel(item.gender)}）`;
}

const CUSTOM_VOICE = "__custom__";

export default function CharacterRegistryModal({
  seriesId,
  seriesTitle,
  open,
  onClose,
  onSaved,
}: Props) {
  const [registry, setRegistry] = useState<CharacterRegistry>(emptyRegistry(seriesId));
  const [loading, setLoading] = useState<boolean>(false);
  const [saving, setSaving] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [savedFlag, setSavedFlag] = useState<boolean>(false);
  const [newWord, setNewWord] = useState<string>("");
  const [newReading, setNewReading] = useState<string>("");
  const [voices, setVoices] = useState<VoicesResponse | null>(null);
  const [discovered, setDiscovered] = useState<DiscoveredCharacter[]>([]);
  const [discovering, setDiscovering] = useState<boolean>(false);
  const [discoverNotice, setDiscoverNotice] = useState<string>("");
  /** 旁白 / 角色行切换为自定义 voice_id 输入框的标记。 */
  const [customVoiceKeys, setCustomVoiceKeys] = useState<Record<string, boolean>>({});
  const [previewKey, setPreviewKey] = useState<string>("");
  const [previewLoadingKey, setPreviewLoadingKey] = useState<string>("");
  const [previewError, setPreviewError] = useState<string>("");
  const [audioRef] = useState<{ current: HTMLAudioElement | null }>({ current: null });

  const stopPreview = useCallback(() => {
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.onended = null;
      audioRef.current = null;
    }
    setPreviewKey("");
    setPreviewLoadingKey("");
  }, [audioRef]);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    setSavedFlag(false);
    setDiscovered([]);
    setDiscoverNotice("");
    setPreviewError("");
    try {
      const data = await api.getCharacters(seriesId);
      setRegistry({ ...emptyRegistry(seriesId), ...data, series_id: seriesId });
    } catch (err) {
      setError("加载角色表失败：" + errorText(err));
      setRegistry(emptyRegistry(seriesId));
    } finally {
      setLoading(false);
    }
    // 音色目录为可选增强：老后端未提供 /api/voices 时回退为裸 voice_id 输入。
    try {
      const catalog = await api.getVoices();
      setVoices(catalog);
    } catch {
      setVoices(null);
    }
  }, [seriesId]);

  useEffect(() => {
    if (open && seriesId) void load();
  }, [open, seriesId, load]);

  useEffect(() => {
    if (!open) {
      stopPreview();
      setCustomVoiceKeys({});
    }
  }, [open, stopPreview]);

  useEffect(
    () => () => {
      if (audioRef.current) {
        audioRef.current.pause();
        audioRef.current = null;
      }
    },
    [audioRef],
  );

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const narratorCatalog = voices ? voices.voices.filter(isNarratorVoice) : [];
  const currentNarrator = voices?.voices.find(
    (item) => item.voice_id === registry.narrator_voice_id,
  );
  const currentNarratorMeta = currentNarrator
    ? [currentNarrator.style, currentNarrator.recommended_for].filter(Boolean).join(" · ")
    : "";

  const updateCharacter = (index: number, patch: Partial<CharacterVoiceEntry>) => {
    setRegistry((current) => {
      const characters = current.characters.map((item, idx) =>
        idx === index ? { ...item, ...patch } : item,
      );
      return { ...current, characters };
    });
    setSavedFlag(false);
  };

  const addCharacter = () => {
    setRegistry((current) => ({
      ...current,
      characters: [
        ...current.characters,
        { ...emptyCharacter(), character_id: `char_${current.characters.length + 1}` },
      ],
    }));
    setSavedFlag(false);
  };

  const removeCharacter = (index: number) => {
    setRegistry((current) => ({
      ...current,
      characters: current.characters.filter((_, idx) => idx !== index),
    }));
    setSavedFlag(false);
  };

  const addOverride = () => {
    const word = newWord.trim();
    const reading = newReading.trim();
    if (!word || !reading) {
      setError("多音字与读音均不能为空");
      return;
    }
    setRegistry((current) => ({
      ...current,
      pronunciation_overrides: {
        ...current.pronunciation_overrides,
        [word]: reading,
      },
    }));
    setNewWord("");
    setNewReading("");
    setSavedFlag(false);
    setError("");
  };

  const removeOverride = (word: string) => {
    setRegistry((current) => {
      const next = { ...current.pronunciation_overrides };
      delete next[word];
      return { ...current, pronunciation_overrides: next };
    });
    setSavedFlag(false);
  };

  const handleDiscover = async () => {
    setDiscovering(true);
    setError("");
    setDiscoverNotice("");
    setSavedFlag(false);
    try {
      const result = await api.discoverCharacters(seriesId, true);
      if (result.registry) {
        setRegistry({ ...emptyRegistry(seriesId), ...result.registry, series_id: seriesId });
        onSaved?.(result.registry);
      } else {
        const fresh = await api.getCharacters(seriesId);
        setRegistry({ ...emptyRegistry(seriesId), ...fresh, series_id: seriesId });
        onSaved?.(fresh);
      }
      const list = result.discovered ?? [];
      setDiscovered(list);
      setDiscoverNotice(
        `已从本漫已入库话次识别 ` +
          `${result.total_discovered ?? list.length} 个角色，` +
          `其中新增 ${result.added_count ?? 0} 个；已有角色的音色配置保持不变。`,
      );
    } catch (err) {
      setError("自动识别角色失败：" + errorText(err));
    } finally {
      setDiscovering(false);
    }
  };

  const handlePreview = async (
    key: string,
    voiceId: string,
    options: { text?: string; speed?: number; pitch?: number },
  ) => {
    if (previewKey === key) {
      stopPreview();
      return;
    }
    stopPreview();
    if (!voiceId.trim()) {
      setPreviewError("请先选择音色再试听");
      return;
    }
    setPreviewError("");
    setPreviewLoadingKey(key);
    try {
      const result = await api.previewVoice({
        voice_id: voiceId.trim(),
        text: options.text && options.text.trim() ? options.text.trim() : undefined,
        speed: options.speed,
        pitch: options.pitch,
        series_id: seriesId,
      });
      const audio = new Audio(result.audio_url);
      audioRef.current = audio;
      audio.onended = () => {
        if (audioRef.current === audio) {
          audioRef.current = null;
          setPreviewKey("");
        }
      };
      setPreviewKey(key);
      await audio.play().catch(() => {
        setPreviewKey("");
        setPreviewError("浏览器未能播放试听音频，请检查自动播放权限或稍后重试");
      });
    } catch (err) {
      setPreviewKey("");
      setPreviewError("试听失败：" + errorText(err));
    } finally {
      setPreviewLoadingKey("");
    }
  };

  const save = async () => {
    setSaving(true);
    setError("");
    try {
      const payload: CharacterRegistry = {
        // 只提交契约锁定字段：后端 CharacterRegistry 为 extra="forbid"，
        // 不能把 series_title / unregistered_count 等只读提示字段写回。
        schema_version: registry.schema_version || "1.0",
        series_id: seriesId,
        narrator_voice_id: registry.narrator_voice_id,
        characters: registry.characters.map((item) => ({
          character_id: item.character_id.trim(),
          canonical_name: item.canonical_name.trim(),
          aliases: item.aliases.map((alias) => alias.trim()).filter(Boolean),
          gender: item.gender,
          visual_notes: item.visual_notes,
          voice_id: item.voice_id.trim(),
          default_speed: item.default_speed ?? 1.0,
          default_pitch: item.default_pitch ?? 0,
        })),
        pronunciation_overrides: registry.pronunciation_overrides,
      };
      if (payload.characters.some((item) => !item.character_id || !item.canonical_name)) {
        setError("角色的 character_id 与 canonical_name 不能为空");
        return;
      }
      const saved = await api.saveCharacters(seriesId, payload);
      setRegistry(saved);
      setSavedFlag(true);
      onSaved?.(saved);
    } catch (err) {
      setError("保存角色表失败：" + errorText(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="console-panel flex max-h-[88vh] w-full max-w-3xl flex-col">
        <div className="flex items-center justify-between border-b border-console-line px-5 py-3">
          <div>
            <h2 className="text-base font-semibold">
              《{seriesTitle || registry.series_title || seriesId}》角色与配音
            </h2>
            <p className="text-xs text-console-muted">
              仅作用于当前漫画《{seriesTitle || registry.series_title || seriesId}》，不同漫画各自独立配置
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
          {error && (
            <div className="rounded-md border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-300">
              {error}
            </div>
          )}

          {loading ? (
            <div className="py-8 text-center text-sm text-console-muted">加载中…</div>
          ) : (
            <>
              <div className="rounded-lg border border-indigo-500/40 bg-indigo-500/10 p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    disabled={discovering}
                    className="flex items-center gap-1.5 rounded-md bg-indigo-500 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
                    onClick={() => void handleDiscover()}
                  >
                    {discovering ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Sparkles className="h-3.5 w-3.5" />
                    )}
                    {discovering ? "正在识别本漫角色…" : "从本漫已入库话次自动识别角色"}
                  </button>
                  <span className="text-[11px] text-indigo-200/80">
                    扫描本漫已识图对话框台词，自动补齐出场角色；不会覆盖你已保存的音色设置。
                  </span>
                </div>
                {discoverNotice && (
                  <div className="mt-2 text-[11px] text-emerald-200">{discoverNotice}</div>
                )}
                {discovered.length > 0 && (
                  <div className="mt-2 grid gap-1.5 sm:grid-cols-2">
                    {discovered.map((item) => (
                      <div
                        key={item.canonical_name}
                        className="rounded border border-console-line/70 bg-black/20 px-2 py-1.5 text-[11px]"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-medium text-slate-100">{item.canonical_name}</span>
                          <span className="text-console-muted">
                            出现 {item.appearances} 次 · 第 {item.episodes.join("、")} 话
                            {item.already_registered ? " · 已在角色表" : ""}
                          </span>
                        </div>
                        {item.sample_lines.length > 0 && (
                          <div className="mt-1 line-clamp-2 text-slate-400">
                            “{item.sample_lines.join("” / “")}”
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
              {registry.characters.length === 0 && (registry.unregistered_count ?? 0) > 0 && (
                <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
                  本漫已入库语料中发现 {(registry.unregistered_count ?? 0)} 位新出场角色尚未加入角色表，
                  点击上方「从本漫已入库话次自动识别角色」即可一键补齐。
                </div>
              )}
              {previewError && (
                <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
                  {previewError}
                </div>
              )}
              <div>
                <div className="mb-1 flex items-center justify-between">
                  <label className="block text-xs text-console-muted">
                    旁白音色{voices ? "（中文音色选单）" : " voice_id"}
                  </label>
                  {voices && (
                    <span className="text-[10px] text-console-muted">
                      共 {voices.voices.length} 个 MiniMax 系统音色 · 默认旁白{" "}
                      {voiceOptionLabel(voices.default_narrator_voice_id, voices)}
                    </span>
                  )}
                </div>
                <div className="flex items-start gap-2">
                  <div className="min-w-0 flex-1">
                    <VoiceSelect
                      value={registry.narrator_voice_id}
                      voices={voices}
                      custom={!!customVoiceKeys["narrator"]}
                      onToggleCustom={(custom) =>
                        setCustomVoiceKeys((current) => ({ ...current, narrator: custom }))
                      }
                      onChange={(voiceId) => {
                        setRegistry((current) => ({ ...current, narrator_voice_id: voiceId }));
                        setSavedFlag(false);
                      }}
                      placeholder="Chinese (Mandarin)_Radio_Host"
                    />
                  </div>
                  <VoicePlayButton
                    active={previewKey === "narrator"}
                    loading={previewLoadingKey === "narrator"}
                    disabled={!registry.narrator_voice_id}
                    onClick={() =>
                      void handlePreview("narrator", registry.narrator_voice_id, {
                        text: "你好，这是当前旁白的配音音色试听效果。",
                      })
                    }
                  />
                </div>
                {currentNarratorMeta && (
                  <div className="mt-1 text-[11px] text-slate-300">{currentNarratorMeta}</div>
                )}
              </div>

              {voices && narratorCatalog.length > 0 && (
                <div>
                  <div className="mb-1.5 flex items-center justify-between">
                    <span className="text-xs font-medium text-console-muted">
                      推荐旁白快捷选用与试听
                    </span>
                    <span className="text-[10px] text-console-muted">
                      点卡片选用 · 点 ▶ 连续对比
                    </span>
                  </div>
                  <div className="grid gap-1.5 sm:grid-cols-2 lg:grid-cols-4">
                    {narratorCatalog.map((item) => {
                      const selected = registry.narrator_voice_id === item.voice_id;
                      const previewId = `narrator-quick-${item.voice_id}`;
                      const selectVoice = () => {
                        setRegistry((current) => ({
                          ...current,
                          narrator_voice_id: item.voice_id,
                        }));
                        setCustomVoiceKeys((current) => ({ ...current, narrator: false }));
                        setSavedFlag(false);
                      };
                      return (
                        <div
                          key={item.voice_id}
                          role="button"
                          tabIndex={0}
                          aria-pressed={selected}
                          onClick={selectVoice}
                          onKeyDown={(event) => {
                            if (event.target !== event.currentTarget) return;
                            if (event.key === "Enter" || event.key === " ") {
                              event.preventDefault();
                              selectVoice();
                            }
                          }}
                          title={`${voiceSelectOptionLabel(item)}${
                            item.recommended_for ? ` · ${item.recommended_for}` : ""
                          }`}
                          className={
                            "cursor-pointer rounded-md border p-2 transition " +
                            (selected
                              ? "border-indigo-500 bg-indigo-500/15"
                              : "border-console-line bg-console-panel-2/50 hover:border-indigo-500/50 hover:bg-white/5")
                          }
                        >
                          <div className="flex items-start justify-between gap-1">
                            <div className="min-w-0">
                              <div className="flex flex-wrap items-center gap-1">
                                <span className="truncate text-xs font-medium text-slate-100">
                                  {item.label}
                                </span>
                                <span className="rounded bg-white/10 px-1 text-[10px] text-slate-300">
                                  {voiceGenderLabel(item.gender)}
                                </span>
                                {selected && (
                                  <span className="rounded bg-indigo-500/30 px-1 text-[10px] text-indigo-200">
                                    当前选用
                                  </span>
                                )}
                              </div>
                              <div className="mt-0.5 truncate text-[10px] text-slate-300">
                                {item.style || "未标注风格"}
                              </div>
                              <div className="truncate text-[10px] text-console-muted">
                                {item.recommended_for || "未标注适用场景"}
                              </div>
                            </div>
                            <button
                              type="button"
                              className={
                                "flex shrink-0 items-center gap-1 rounded border px-1.5 py-1 text-[10px] transition disabled:opacity-50 " +
                                (previewKey === previewId
                                  ? "border-emerald-500/60 bg-emerald-500/20 text-emerald-100"
                                  : "border-console-line text-slate-200 hover:bg-white/5")
                              }
                              disabled={previewLoadingKey === previewId}
                              title={
                                previewKey === previewId
                                  ? `停止试听 ${item.label}`
                                  : `试听 ${item.label}`
                              }
                              aria-label={
                                previewKey === previewId
                                  ? `停止试听 ${item.label}`
                                  : `试听 ${item.label}`
                              }
                              onClick={(event) => {
                                event.stopPropagation();
                                void handlePreview(previewId, item.voice_id, {
                                  text: "你好，这是当前旁白的配音音色试听效果。",
                                });
                              }}
                            >
                              {previewLoadingKey === previewId ? (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              ) : previewKey === previewId ? (
                                <Square className="h-3 w-3" />
                              ) : (
                                <Play className="h-3 w-3" />
                              )}
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}

              <div>
                <div className="mb-2 flex items-center justify-between">
                  <span className="text-xs font-medium text-console-muted">角色列表</span>
                  <button
                    type="button"
                    className="flex items-center gap-1 rounded border border-console-line px-2 py-1 text-xs hover:bg-white/5"
                    onClick={addCharacter}
                  >
                    <Plus className="h-3.5 w-3.5" />
                    添加角色
                  </button>
                </div>
                {registry.characters.length === 0 && (
                  <div className="rounded-md border border-dashed border-console-line px-3 py-4 text-center text-xs text-console-muted">
                    还没有角色。可点击上方「从本漫已入库话次自动识别角色」一键补齐，或手动添加角色后为切片轨指定专属音色。
                  </div>
                )}
                <div className="space-y-3">
                  {registry.characters.map((character, index) => (
                    <div
                      key={index}
                      className="rounded-lg border border-console-line bg-console-panel-2/50 p-3"
                    >
                      <div className="grid grid-cols-2 gap-2 md:grid-cols-4">
                        <Field label="character_id">
                          <input
                            className="console-input w-full"
                            value={character.character_id}
                            onChange={(event) =>
                              updateCharacter(index, { character_id: event.target.value })
                            }
                          />
                        </Field>
                        <Field label="标准名">
                          <input
                            className="console-input w-full"
                            value={character.canonical_name}
                            onChange={(event) =>
                              updateCharacter(index, { canonical_name: event.target.value })
                            }
                          />
                        </Field>
                        <Field label="性别">
                          <select
                            className="console-input w-full"
                            value={character.gender}
                            onChange={(event) =>
                              updateCharacter(index, { gender: event.target.value as Gender })
                            }
                          >
                            <option value="unknown">unknown 未知</option>
                            <option value="male">male 男</option>
                            <option value="female">female 女</option>
                          </select>
                        </Field>
                        <Field label="音色 voice_id">
                          <div className="flex items-start gap-1">
                            <div className="min-w-0 flex-1">
                              <VoiceSelect
                                value={character.voice_id}
                                voices={voices}
                                custom={!!customVoiceKeys[`char-${index}`]}
                                onToggleCustom={(custom) =>
                                  setCustomVoiceKeys((current) => ({
                                    ...current,
                                    [`char-${index}`]: custom,
                                  }))
                                }
                                onChange={(voiceId) => {
                                  updateCharacter(index, { voice_id: voiceId });
                                  stopPreview();
                                }}
                                placeholder="留空自动路由"
                              />
                            </div>
                            <VoicePlayButton
                              active={previewKey === `char-${index}`}
                              loading={previewLoadingKey === `char-${index}`}
                              disabled={!character.voice_id}
                              onClick={() =>
                                void handlePreview(`char-${index}`, character.voice_id, {
                                  text: `你好，这是${character.canonical_name || "当前角色"}的配音音色试听效果。`,
                                  speed: character.default_speed,
                                  pitch: character.default_pitch,
                                })
                              }
                            />
                          </div>
                        </Field>
                      </div>
                      <div className="mt-2 grid grid-cols-2 gap-2 md:grid-cols-4">
                        <Field label="别名（逗号分隔）">
                          <input
                            className="console-input w-full"
                            value={character.aliases.join(", ")}
                            onChange={(event) =>
                              updateCharacter(index, {
                                aliases: event.target.value
                                  .split(/[,，]/)
                                  .map((item) => item.trim())
                                  .filter(Boolean),
                              })
                            }
                            placeholder="林夏, 夏夏"
                          />
                        </Field>
                        <Field label="默认语速 speed">
                          <input
                            className="console-input w-full"
                            type="number"
                            min={0.5}
                            max={2}
                            step={0.05}
                            value={character.default_speed ?? 1}
                            onChange={(event) =>
                              updateCharacter(index, { default_speed: Number(event.target.value) })
                            }
                          />
                        </Field>
                        <Field label="音高偏移 pitch">
                          <input
                            className="console-input w-full"
                            type="number"
                            min={-12}
                            max={12}
                            step={1}
                            value={character.default_pitch}
                            onChange={(event) =>
                              updateCharacter(index, { default_pitch: Number(event.target.value) })
                            }
                          />
                        </Field>
                        <div className="flex items-end justify-end">
                          <button
                            type="button"
                            className="flex items-center gap-1 rounded px-2 py-1 text-xs text-red-400 hover:bg-red-500/10"
                            onClick={() => removeCharacter(index)}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                            删除角色
                          </button>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              <div>
                <div className="mb-2 text-xs font-medium text-console-muted">多音字读音表</div>
                <div className="space-y-2">
                  {Object.entries(registry.pronunciation_overrides).map(([word, reading]) => (
                    <div key={word} className="flex items-center gap-2 text-sm">
                      <span className="w-24 truncate rounded bg-white/5 px-2 py-1">{word}</span>
                      <span className="text-console-muted">→</span>
                      <span className="flex-1 truncate">{reading}</span>
                      <button
                        type="button"
                        className="rounded p-1 text-console-muted hover:bg-red-500/10 hover:text-red-400"
                        onClick={() => removeOverride(word)}
                        title="删除读音"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  ))}
                </div>
                <div className="mt-2 flex items-center gap-2">
                  <input
                    className="console-input w-28"
                    placeholder="多音字"
                    value={newWord}
                    onChange={(event) => setNewWord(event.target.value)}
                  />
                  <input
                    className="console-input flex-1"
                    placeholder="读音（如 行 xing）"
                    value={newReading}
                    onChange={(event) => setNewReading(event.target.value)}
                  />
                  <button
                    type="button"
                    className="rounded border border-console-line px-2 py-1.5 text-xs hover:bg-white/5"
                    onClick={addOverride}
                  >
                    添加
                  </button>
                </div>
              </div>
            </>
          )}
        </div>

        <div className="flex items-center justify-between border-t border-console-line px-5 py-3">
          <div className="flex items-center gap-3 text-xs">
            {savedFlag && <span className="text-emerald-400">已保存角色表</span>}
            <button
              type="button"
              className="flex items-center gap-1 text-console-muted hover:text-white"
              onClick={() => void load()}
            >
              <RotateCcw className="h-3.5 w-3.5" />
              重新加载
            </button>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              className="rounded-md border border-console-line px-3 py-1.5 text-sm text-slate-200 hover:bg-white/5"
              onClick={onClose}
            >
              关闭
            </button>
            <button
              type="button"
              disabled={saving || loading}
              className="flex items-center gap-1.5 rounded-md bg-indigo-500 px-3 py-1.5 text-sm font-medium text-white hover:bg-indigo-400 disabled:opacity-50"
              onClick={() => void save()}
            >
              <Save className="h-4 w-4" />
              {saving ? "保存中…" : "保存角色表"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <label className="mb-0.5 block text-[11px] text-console-muted">{label}</label>
      {children}
    </div>
  );
}

interface VoiceSelectProps {
  value: string;
  voices: VoicesResponse | null;
  custom: boolean;
  onToggleCustom: (custom: boolean) => void;
  onChange: (voiceId: string) => void;
  placeholder?: string;
}

/** 中文音色选单：按 推荐旁白 / 男角色音色 / 女角色音色 / 其他 分组；目录缺失时退化为裸输入框。 */
function VoiceSelect({
  value,
  voices,
  custom,
  onToggleCustom,
  onChange,
  placeholder,
}: VoiceSelectProps) {
  if (!voices) {
    return (
      <input
        className="console-input w-full"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder ?? "留空自动路由"}
      />
    );
  }
  const known = voices.voices.some((item) => item.voice_id === value);
  if (custom || (value !== "" && !known)) {
    return (
      <div className="space-y-1">
        <div className="flex items-center gap-1.5">
          <input
            className="console-input min-w-0 flex-1"
            value={value}
            onChange={(event) => onChange(event.target.value)}
            placeholder="输入自定义 voice_id（MiniMax 合法音色 ID）"
          />
          <button
            type="button"
            className="shrink-0 rounded border border-console-line px-2 py-1 text-[11px] text-console-muted hover:bg-white/5 hover:text-white"
            onClick={() => onToggleCustom(false)}
          >
            返回选单
          </button>
        </div>
      </div>
    );
  }
  const narrator = voices.voices.filter(isNarratorVoice);
  const male = voices.voices.filter(
    (item) => !isNarratorVoice(item) && item.gender === "male",
  );
  const female = voices.voices.filter(
    (item) => !isNarratorVoice(item) && item.gender === "female",
  );
  const others = voices.voices.filter(
    (item) => !isNarratorVoice(item) && item.gender !== "male" && item.gender !== "female",
  );
  const renderOptions = (items: typeof voices.voices) =>
    items.map((item) => (
      <option key={item.voice_id} value={item.voice_id}>
        {voiceSelectOptionLabel(item)}
      </option>
    ));
  return (
    <select
      className="console-input w-full"
      value={value}
      onChange={(event) => {
        if (event.target.value === CUSTOM_VOICE) {
          onToggleCustom(true);
          return;
        }
        onChange(event.target.value);
      }}
    >
      <option value="">未选择（留空自动路由）</option>
      {narrator.length > 0 && (
        <optgroup label={`推荐旁白（${narrator.length}）`}>{renderOptions(narrator)}</optgroup>
      )}
      {male.length > 0 && (
        <optgroup label={`男角色音色（${male.length}）`}>{renderOptions(male)}</optgroup>
      )}
      {female.length > 0 && (
        <optgroup label={`女角色音色（${female.length}）`}>{renderOptions(female)}</optgroup>
      )}
      {others.length > 0 && <optgroup label="其他">{renderOptions(others)}</optgroup>}
      <option value={CUSTOM_VOICE}>自定义 voice_id…</option>
    </select>
  );
}

interface VoicePlayButtonProps {
  active: boolean;
  loading: boolean;
  onClick: () => void;
  disabled?: boolean;
}

function VoicePlayButton({ active, loading, onClick, disabled }: VoicePlayButtonProps) {
  return (
    <button
      type="button"
      disabled={disabled || loading}
      className={
        "flex shrink-0 items-center gap-1 rounded border px-2 py-1.5 text-[11px] transition disabled:opacity-50 " +
        (active
          ? "border-emerald-500/60 bg-emerald-500/20 text-emerald-100"
          : "border-console-line text-slate-200 hover:bg-white/5")
      }
      onClick={onClick}
      title={active ? "停止试听" : "试听该音色"}
      aria-label={active ? "停止试听" : "试听该音色"}
    >
      {loading ? (
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
      ) : active ? (
        <Square className="h-3.5 w-3.5" />
      ) : (
        <Play className="h-3.5 w-3.5" />
      )}
      {loading ? "合成中" : active ? "停止" : "试听"}
    </button>
  );
}
