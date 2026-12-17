/**
 * ComicLens Studio M4 审核台 —— 与后端 Pydantic v2 Schema 严格对齐的 TypeScript 类型定义。
 *
 * 所有路径字段（image_relpath / relpath / url）均为相对路径或 `/api/media/...` 相对 URL，
 * 绝不含宿主机绝对路径。
 */

// ---------------------------------------------------------------------------
// 基础枚举
// ---------------------------------------------------------------------------

export type ProjectMode = "deep_commentary" | "promo_hook";
export type VisualCardKind = "title_card" | "annotation_zoom" | "split_compare" | "raw_panel";
export type ScriptTrack = "commentary" | "clip_dialogue";
export type AudioScene = "analysis_dry" | "drama_clip";
export type Emotion =
  | "neutral"
  | "happy"
  | "sad"
  | "angry"
  | "fearful"
  | "disgusted"
  | "surprised"
  | "fluent";
export type SoundEffectId = "" | "spacious_echo" | "auditorium_echo" | "lofi_telephone" | "robotic";
export type BgmMood = "tension" | "action" | "emotional" | "epic";
export type RenderMode = "draft" | "final";
export type JobStatus = "queued" | "running" | "succeeded" | "failed";
export type JobStage = "visual_cards" | "tts" | "timeline" | "render" | "done";
export type Gender = "male" | "female" | "unknown";

export const EMOTIONS: readonly Emotion[] = [
  "neutral",
  "happy",
  "sad",
  "angry",
  "fearful",
  "disgusted",
  "surprised",
  "fluent",
];

export const EMOTION_LABELS: Record<Emotion, string> = {
  neutral: "中性 neutral",
  happy: "开心 happy",
  sad: "悲伤 sad",
  angry: "愤怒 angry",
  fearful: "恐惧 fearful",
  disgusted: "厌恶 disgusted",
  surprised: "惊讶 surprised",
  fluent: "流畅 fluent",
};

export const SOUND_EFFECTS: readonly SoundEffectId[] = [
  "",
  "spacious_echo",
  "auditorium_echo",
  "lofi_telephone",
  "robotic",
];

export const VISUAL_KIND_LABELS: Record<VisualCardKind, string> = {
  title_card: "标题观点卡",
  annotation_zoom: "红圈批注放大",
  split_compare: "前后对比分屏",
  raw_panel: "原画直出",
};

// ---------------------------------------------------------------------------
// 工作区 / 系列 / 项目 / 角色表
// ---------------------------------------------------------------------------

export interface ApiErrorEnvelope {
  detail: string;
  errors?: Array<{ loc: string[]; msg: string; type: string }>;
  failed_metrics?: ComplianceMetricResult[];
  failed_metric_ids?: string[];
  job_id?: string;
}

export interface ProjectSummary {
  project_id: string;
  mode: ProjectMode;
  source_episodes: number[];
  plan_approved: boolean;
  compliance_passed: boolean;
  has_draft: boolean;
  has_final: boolean;
}

export interface SeriesSummary {
  series_id: string;
  series_title: string;
  episode_count: number;
  ingested_episodes: number[];
  partial_episodes?: number[];
  ingested_count?: number;
  projects: ProjectSummary[];
}

export interface CharacterVoiceEntry {
  character_id: string;
  canonical_name: string;
  aliases: string[];
  gender: Gender;
  visual_notes?: string;
  voice_id: string;
  default_speed?: number;
  default_pitch: number;
}

export interface CharacterRegistry {
  schema_version: string;
  series_id: string;
  narrator_voice_id: string;
  characters: CharacterVoiceEntry[];
  pronunciation_overrides: Record<string, string>;
  series_title?: string;
  unregistered_count?: number;
}

export interface VoiceOption {
  voice_id: string;
  label: string;
  gender: Gender;
  recommended_for_narrator: boolean;
  category?: "narrator" | "male" | "female" | string;
  style?: string;
  recommended_for?: string;
}

export interface VoicesResponse {
  default_narrator_voice_id: string;
  voices: VoiceOption[];
}

export interface VoicePreviewRequest {
  voice_id: string;
  text?: string;
  speed?: number;
  pitch?: number;
  series_id?: string;
}

export interface VoicePreviewResponse {
  audio_url: string;
  voice_id: string;
  text?: string;
  cache_hit?: boolean;
}

export interface CharacterDiscoveryStats {
  appearances: number;
  episodes: number[];
  sample_lines: string[];
}

export interface DiscoveredCharacter extends CharacterDiscoveryStats {
  canonical_name: string;
  already_registered: boolean;
}

export interface CharacterDiscoverResponse {
  series_id: string;
  series_title: string;
  added_count: number;
  total_discovered: number;
  registry?: CharacterRegistry;
  discovered?: DiscoveredCharacter[];
  stats: Record<string, CharacterDiscoveryStats>;
}

export interface ComplianceThresholds {
  min_commentary_char_ratio: number;
  max_unique_panel_quote_ratio: number;
  max_consecutive_raw_panels: number;
  min_visual_card_duration_ratio: number;
  ending_spoiler_tail_ratio: number;
}

export interface ProjectConfig {
  schema_version: string;
  project_id: string;
  series_id: string;
  mode: ProjectMode;
  source_episodes: number[];
  aspect_ratio: "16:9";
  target_duration_sec: [number, number];
  thresholds: ComplianceThresholds;
  created_at: string;
}

// ---------------------------------------------------------------------------
// 卡点 #1：编辑策划
// ---------------------------------------------------------------------------

export interface HighlightClipRange {
  clip_id: string;
  title: string;
  start_panel_key: string;
  end_panel_key: string;
  panel_keys: string[];
  explosion_reason: string;
  suggested_bgm_mood: BgmMood;
}

export interface AnalysisDimension {
  dim_id: string;
  heading: string;
  thesis: string;
  evidence_panel_keys: string[];
}

export interface EditorialPlan {
  schema_version: string;
  project_id: string;
  core_thesis: string;
  title_candidates: string[];
  selected_title: string;
  opening_hook: string;
  opening_hook_panel_keys: string[];
  highlight_clips: HighlightClipRange[];
  analysis_dimensions: AnalysisDimension[];
  omitted_plot_notes: string[];
  human_notes: string;
  approved: boolean;
  approved_at: string;
}

export interface PlanResponse {
  project: ProjectConfig;
  editorial_plan: EditorialPlan;
  /** panel_key → /api/media/... 缩略图 URL */
  panel_thumbnails: Record<string, string>;
  missing_panel_keys: string[];
  total_valid_panels: number;
}

export interface ApprovePlanRequest {
  selected_title?: string;
  title_index?: number;
  human_notes?: string;
}

// ---------------------------------------------------------------------------
// 卡点 #2：双轨脚本 / 聚焦对照卡 / 单句试听
// ---------------------------------------------------------------------------

export interface VisualDirective {
  kind: VisualCardKind;
  panel_keys: string[];
  card_headline: string;
  card_subtext: string;
  annotation_bbox: number[] | null;
  compare_labels: string[];
  rendered_card_relpath: string;
}

export interface ScriptBeat {
  beat_id: string;
  section_id: string;
  track: ScriptTrack;
  audio_scene: AudioScene;
  speaker: string;
  narration_text: string;
  tts_text: string;
  emotion: Emotion;
  emotion_instruction: string;
  sound_effect: SoundEffectId;
  speed: number;
  visual: VisualDirective;
  estimated_duration_ms: number;
}

export interface ProjectScript {
  schema_version: string;
  project_id: string;
  mode: ProjectMode;
  selected_title: string;
  beats: ScriptBeat[];
  script_content_hash: string;
}

export interface FocusedReviewCard {
  panel_key: string;
  image_relpath: string;
  image_url: string;
  original_text: string;
  translated_text: string;
  scene_summary: string;
  key_focus_bbox: number[] | null;
  beat_ids: string[];
}

export interface HitlStats {
  selected_panel_count: number;
  total_valid_panels: number;
  skipped_panel_count: number;
  skip_ratio: number;
}

export interface ScriptResponse {
  script: ProjectScript;
  compliance_report: ComplianceReport;
  focused_review_cards: FocusedReviewCard[];
  hitl_stats: HitlStats;
}

export interface PreviewTtsRequest {
  tts_text?: string;
  speaker?: string;
  emotion?: Emotion;
  emotion_instruction?: string;
  sound_effect?: SoundEffectId;
  speed?: number;
}

export interface PreviewTtsResponse {
  beat_id: string;
  voice_id: string;
  fingerprint: string;
  duration_ms: number;
  cache_hit: boolean;
  audio_url: string;
}

// ---------------------------------------------------------------------------
// 卡点 #3：合规 / 渲染任务 / 产出
// ---------------------------------------------------------------------------

export type ComplianceMetricId =
  | "commentary_char_ratio"
  | "unique_panel_quote_ratio"
  | "max_consecutive_raw_panels"
  | "visual_card_duration_ratio"
  | "no_ending_spoiler";

export interface ComplianceMetricResult {
  metric_id: ComplianceMetricId;
  label: string;
  actual_value: number | boolean;
  threshold_desc: string;
  passed: boolean;
  details: string;
}

export interface ComplianceReport {
  schema_version: string;
  project_id: string;
  script_content_hash: string;
  evaluated_at: string;
  duration_source: "estimated" | "actual_tts";
  metrics: ComplianceMetricResult[];
  all_passed: boolean;
  quoted_panel_keys: string[];
  total_valid_source_panels: number;
  manual_override: boolean;
  override_reason: string;
}

export interface ComplianceStatusResponse {
  compliance_report: ComplianceReport;
  stale: boolean;
  script_content_hash: string;
  all_passed: boolean;
  manual_override: boolean;
  override_reason: string;
  failed_metrics: ComplianceMetricResult[];
}

export interface RenderRequest {
  mode: RenderMode;
  bgm_analysis?: string;
  bgm_drama?: string;
}

export interface RenderOutputEntry {
  mode: RenderMode;
  ready: boolean;
  relpath: string;
  url: string | null;
  size_bytes: number;
  updated_at: string;
}

export interface OutputsResponse {
  series_id: string;
  project_id: string;
  draft: RenderOutputEntry;
  final: RenderOutputEntry;
}

export interface JobEvent {
  seq: number;
  type: string;
  job_id: string;
  status: JobStatus;
  stage: JobStage;
  progress: number;
  message: string;
  timestamp: string;
  output_url?: string;
  duration_ms?: number;
  tts_cache_hit_rate?: number;
  segment_cache_hit_rate?: number;
}

export interface RenderJob {
  job_id: string;
  series_id: string;
  project_id: string;
  mode: RenderMode;
  status: JobStatus;
  stage: JobStage;
  progress: number;
  message: string;
  error: string;
  created_at: string;
  started_at: string;
  finished_at: string;
  updated_at: string;
  output_url: string;
  output_relpath: string;
  duration_ms: number;
  timeline_duration_ms: number;
  tts_cache_hit_rate: number;
  tts_cache_hits: number;
  tts_cache_misses: number;
  segment_cache_hit_rate: number;
  segment_cache_hits: number;
  segment_cache_misses: number;
  events: JobEvent[];
}

// ---------------------------------------------------------------------------
// M4.5：语料入库（目录预览 / 远程抓取 / 本地上传 / SSE 进度）
// ---------------------------------------------------------------------------

export interface CatalogEpisodePreview {
  episode_no: number;
  title: string;
  is_locked: boolean;
  already_ingested: boolean;
  ingested_stages: string[];
}

export interface CatalogPreview {
  suggested_series_id: string;
  series_title: string;
  source_platform: string;
  source_url: string;
  episode_count: number;
  episodes: CatalogEpisodePreview[];
}

export type IngestJobStatus = "queued" | "running" | "succeeded" | "failed";
export type IngestStage = "queued" | "s1_crawl" | "s2_segment" | "s3_vision" | "done";

export interface IngestEpisodeResult {
  episode_no: number;
  status: "succeeded" | "failed";
  stages: string[];
  panels_total: number;
  valid_panels: number;
  cache_hits: number;
  cache_misses: number;
  vlm_calls: number;
  images: number;
  error: string;
}

export interface IngestEvent {
  seq: number;
  type: string;
  job_id: string;
  status: IngestJobStatus;
  stage: IngestStage;
  progress: number;
  current_episode: number;
  message: string;
  timestamp: string;
  data?: IngestEpisodeResult;
  current_episode_index?: number;
  completed_episodes?: number;
  total_episodes?: number;
  episode_progress?: number;
  stage_detail?: string;
  valid_panels?: number;
  cache_hits?: number;
  vlm_calls?: number;
  elapsed_ms?: number;
}

export interface IngestLogEntry {
  seq: number;
  timestamp: string;
  stage: string;
  episode_no: number;
  message: string;
}

export interface IngestJob {
  job_id: string;
  series_id: string;
  series_title: string;
  mode: "remote" | "upload";
  status: IngestJobStatus;
  stage: IngestStage;
  progress: number;
  current_episode: number;
  total_episodes: number;
  succeeded_episodes: number[];
  failed_episodes: number[];
  episode_results: IngestEpisodeResult[];
  total_panels: number;
  valid_panels: number;
  cache_hits: number;
  cache_misses: number;
  vlm_calls: number;
  error: string;
  message: string;
  vision_model: string;
  created_at: string;
  updated_at: string;
  started_at: string;
  finished_at: string;
  events: IngestEvent[];
  requested_episodes?: number[];
  current_episode_index?: number;
  completed_episodes?: number;
  episode_progress?: number;
  stage_detail?: string;
  elapsed_ms?: number;
  recent_logs?: IngestLogEntry[];
}

export interface ActiveIngestJobResponse {
  active: boolean;
  job: IngestJob | null;
}

export interface EpisodeInfo {
  episode_no: number;
  title: string;
  source_url: string;
  is_locked: boolean;
  ingested_stages: string[];
  total_panels: number;
  valid_panel_count: number;
  vision_panel_count: number;
  thumbnail_url: string;
  ingest_status?: "ready" | "partial" | "none";
  used_by_projects?: string[];
}

export interface EpisodeListResponse {
  series_id: string;
  series_title: string;
  episode_count: number;
  episodes: EpisodeInfo[];
  ready_count?: number;
  partial_count?: number;
}

export interface BgmItem {
  filename: string;
  relpath: string;
  size_bytes: number;
  audio_url: string;
}

export interface BgmListResponse {
  series_id: string;
  items: BgmItem[];
}
