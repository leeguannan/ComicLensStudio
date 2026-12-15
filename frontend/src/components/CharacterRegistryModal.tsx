/**
 * 轻量角色音色注册表弹窗：编辑全局角色名、别名、性别、MiniMax voice_id 与多音字读音。
 */

import { useCallback, useEffect, useState } from "react";
import { Plus, RotateCcw, Save, Trash2, X } from "lucide-react";
import { ApiError, api } from "../api/client";
import type {
  CharacterRegistry,
  CharacterVoiceEntry,
  Gender,
} from "../types/api";

interface Props {
  seriesId: string;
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

export default function CharacterRegistryModal({ seriesId, open, onClose, onSaved }: Props) {
  const [registry, setRegistry] = useState<CharacterRegistry>(emptyRegistry(seriesId));
  const [loading, setLoading] = useState<boolean>(false);
  const [saving, setSaving] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [savedFlag, setSavedFlag] = useState<boolean>(false);
  const [newWord, setNewWord] = useState<string>("");
  const [newReading, setNewReading] = useState<string>("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    setSavedFlag(false);
    try {
      const data = await api.getCharacters(seriesId);
      setRegistry({ ...emptyRegistry(seriesId), ...data, series_id: seriesId });
    } catch (err) {
      setError("加载角色表失败：" + errorText(err));
      setRegistry(emptyRegistry(seriesId));
    } finally {
      setLoading(false);
    }
  }, [seriesId]);

  useEffect(() => {
    if (open && seriesId) void load();
  }, [open, seriesId, load]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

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

  const save = async () => {
    setSaving(true);
    setError("");
    try {
      const payload: CharacterRegistry = {
        ...registry,
        series_id: seriesId,
        characters: registry.characters.map((item) => ({
          ...item,
          character_id: item.character_id.trim(),
          canonical_name: item.canonical_name.trim(),
          aliases: item.aliases.map((alias) => alias.trim()).filter(Boolean),
          voice_id: item.voice_id.trim(),
        })),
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
            <h2 className="text-base font-semibold">角色与音色注册表</h2>
            <p className="text-xs text-console-muted">
              系列 {seriesId} · 多音色路由与多音字读音（只保存在角色表）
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
              <div>
                <label className="mb-1 block text-xs text-console-muted">旁白音色 voice_id</label>
                <input
                  className="console-input w-full"
                  value={registry.narrator_voice_id}
                  onChange={(event) => {
                    setRegistry((current) => ({ ...current, narrator_voice_id: event.target.value }));
                    setSavedFlag(false);
                  }}
                  placeholder="Chinese (Mandarin)_Radio_Host"
                />
              </div>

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
                    还没有角色。添加角色后可为切片轨指定专属音色。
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
                        <Field label="voice_id">
                          <input
                            className="console-input w-full"
                            value={character.voice_id}
                            onChange={(event) =>
                              updateCharacter(index, { voice_id: event.target.value })
                            }
                            placeholder="留空自动路由"
                          />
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
