# SCHEMAS_CONTRACT.md — ComicLens Studio 全量数据契约（Pydantic v2）

> **状态**：LOCKED（v1.0）  
> **实现落位**：`backend/src/comiclens/core/schemas.py`  
> **原则**：本文档定义的类名、字段名、类型、枚举与校验规则为唯一真理源。研发 Agent 必须逐字落实，严禁私自改名、增删必填字段或放宽校验。

---

## 0. 全局基础约束与共享类型

### 0.1 通用基类与正则
- 所有持久化模型继承 `_StrictModel(BaseModel)`：`model_config = ConfigDict(extra="forbid")`（或顶层配置允许忽略未知注释字段，但业务契约一律严格校验，防止 Agent 拼错字段名静默丢失）。
- **全局分镜复合键（`PanelKey`）**：
  - 正则：`^ep\d{3,}:p_\d{3,}$`（示例：`ep001:p_012`、`ep012:p_108`）
  - 辅助构造函数：`make_panel_key(episode_no: int, panel_index: int) -> str` → `f"ep{episode_no:03d}:p_{panel_index:03d}"`
- **相对路径强制校验（`RelPathStr`）**：
  - 任何路径字段（`*_relpath` / `*_path`）必须通过验证器：
    - 禁止以 `/`、`\`、`~` 开头，禁止 Windows 盘符（如 `C:\`），禁止包含 `..` 路径穿越段。
- **双文本隔离校验**：
  - `narration_text` 禁止包含 `<#`、`#>`、`[sfx:`、`</` 等任何控制标签（正则拦截：`r"(<#.*?#>|\[sfx:[^\]]+\])"`）。
- **持久化版本戳**：
  - 所有顶层 JSON 产物均包含 `schema_version: str = "1.0"`。

---

## 1. Plane 1：语料资产库契约（`corpus/`）

### 1.1 `corpus/catalog.json` — `SeriesCatalog`

```python
class EpisodeCatalogItem(BaseModel):
    episode_no: int = Field(..., ge=1)
    title: str = ""
    source_url: str = ""                 # 远程 URL 或 "local://..." 逻辑标识，严禁写本机绝对路径
    published_date: str = ""
    is_locked: bool = False
    ingested_stages: list[Literal["s1_raw", "s2_panels", "s3_vision"]] = Field(default_factory=list)

class SeriesCatalog(BaseModel):
    schema_version: str = "1.0"
    series_id: str = Field(..., min_length=1)
    series_title: str = Field(..., min_length=1)
    source_platform: Literal["webtoon", "naver", "local", "other"] = "local"
    source_url: str = ""
    source_language: Literal["ko", "en", "ja", "zh", "other"] = "ko"
    episodes: list[EpisodeCatalogItem] = Field(default_factory=list)
```

### 1.2 `corpus/characters.json` — `CharacterRegistry`
> 替代旧项目 `StoryBibleV2` 的轻量全局角色-音色映射表，**不承载剧情快照、不阻塞流水线**。

```python
class CharacterVoiceEntry(BaseModel):
    character_id: str = Field(..., min_length=1)         # 如 "char_protagonist"
    canonical_name: str = Field(..., min_length=1)       # 规范中文名
    aliases: list[str] = Field(default_factory=list)     # 别名/原文名/称呼
    gender: Literal["male", "female", "unknown"] = "unknown"
    visual_notes: str = ""                               # 简短发色/特征，仅作 VLM 辅助参考
    voice_id: str = ""                                   # MiniMax 音色 ID，空则走性别默认池
    default_speed: float = Field(default=1.0, ge=0.5, le=2.0)
    default_pitch: int = Field(default=0, ge=-12, le=12)

class CharacterRegistry(BaseModel):
    schema_version: str = "1.0"
    series_id: str
    narrator_voice_id: str = "Chinese (Mandarin)_Radio_Host"
    characters: list[CharacterVoiceEntry] = Field(default_factory=list)
    pronunciation_overrides: dict[str, str] = Field(default_factory=dict)  # 多音字仅用于 tts_text
```

### 1.3 `corpus/episodes/ep_NNN/02_panels/panels.json` — `EpisodePanelsManifest`

```python
class PanelRecord(BaseModel):
    panel_key: str                       # 必须匹配 ^ep\d{3,}:p_\d{3,}$
    episode_no: int = Field(..., ge=1)
    panel_index: int = Field(..., ge=1)
    image_relpath: str                   # 相对于 series_root，例："corpus/episodes/ep_001/02_panels/p_001.png"
    width: int = Field(..., gt=0)
    height: int = Field(..., gt=0)
    content_sha256: str = Field(..., min_length=64, max_length=64)
    is_blank: bool = False
    is_ultra_thin: bool = False
    is_blacklisted: bool = False         # 片尾版权页 dHash 黑名单标记

    @property
    def is_valid(self) -> bool:
        return not (self.is_blank or self.is_ultra_thin or self.is_blacklisted)

class EpisodePanelsManifest(BaseModel):
    schema_version: str = "1.0"
    series_id: str
    episode_no: int = Field(..., ge=1)
    total_panels: int = Field(..., ge=0)
    valid_panel_count: int = Field(..., ge=0)
    panels: list[PanelRecord] = Field(default_factory=list)
```

### 1.4 `corpus/episodes/ep_NNN/03_vision/vision.json` — `EpisodeVisionManifest`

```python
class DialogueBubble(BaseModel):
    speaker: str = "unknown"             # 角色名 / "narrator" / "unknown"
    kind: Literal["dialogue", "thought", "narration_box", "sfx_text", "sign"] = "dialogue"
    original_text: str = ""              # 保留原语言文本，供卡点 #2 按需精校
    translated_text: str = ""            # 流畅中文意译
    emotion: str = "neutral"             # 情绪提示（neutral/angry/happy/sad/fearful/surprised/disgusted）
    bbox_norm: list[float] | None = None # 可选归一化框 [x1, y1, x2, y2] in [0, 1]

class PanelVisionRecord(BaseModel):
    panel_key: str                       # epNNN:p_MMM
    content_sha256: str                  # 与 panels.json 对齐，用于缓存失效判定
    vision_model: str                    # 例："qwen3.7-plus"
    prompt_version: str                  # 例："v1"
    scene_summary: str = ""              # 画面动作/表情/构图简述（中文）
    characters_visible: list[str] = Field(default_factory=list)
    dramatic_score: int = Field(default=1, ge=1, le=5)  # 1=过渡, 5=核心爆发名场面（供 Planner 定位切片）
    key_focus_bbox: list[float] | None = None           # [x1, y1, x2, y2] in [0,1]，供红圈放大批注
    dialogues: list[DialogueBubble] = Field(default_factory=list)
    untranslated_warnings: list[str] = Field(default_factory=list)  # 韩/英/日文残留字段名告警

class EpisodeVisionManifest(BaseModel):
    schema_version: str = "1.0"
    series_id: str
    episode_no: int = Field(..., ge=1)
    vision_model: str
    prompt_version: str
    panels: list[PanelVisionRecord] = Field(default_factory=list)
```

---

## 2. Plane 2：选题成片工厂契约（`projects/{project_id}/`）

### 2.1 `project.json` — `ProjectConfig`

```python
ProjectMode = Literal["deep_commentary", "promo_hook"]  # M1-M4 仅实现 deep_commentary

class ComplianceThresholds(BaseModel):
    min_commentary_char_ratio: float = Field(default=0.70, ge=0.0, le=1.0)
    max_unique_panel_quote_ratio: float = Field(default=0.20, ge=0.0, le=1.0)
    max_consecutive_raw_panels: int = Field(default=6, ge=1)
    min_visual_card_duration_ratio: float = Field(default=0.45, ge=0.0, le=1.0)
    ending_spoiler_tail_ratio: float = Field(default=0.15, ge=0.0, le=0.5)

class ProjectConfig(BaseModel):
    schema_version: str = "1.0"
    project_id: str = Field(..., min_length=1)
    series_id: str = Field(..., min_length=1)
    mode: ProjectMode = "deep_commentary"
    source_episodes: list[int] = Field(..., min_length=1)  # 升序去重，例：[1, 2, 3, 4, 5]
    aspect_ratio: Literal["16:9"] = "16:9"
    target_duration_sec: tuple[int, int] = (360, 480)      # 6–8 分钟
    thresholds: ComplianceThresholds = Field(default_factory=ComplianceThresholds)
    created_at: str = ""
```

### 2.2 `01_plan/editorial_plan.json` — `EditorialPlan`（卡点 #1 交付物）

```python
class HighlightClipRange(BaseModel):
    clip_id: str                         # 例："clip_01"
    title: str                           # 切片主题名
    start_panel_key: str                 # 必须符合 PanelKey 格式
    end_panel_key: str                   # 必须符合 PanelKey 格式（含同一话内或跨话连续校验）
    panel_keys: list[str] = Field(..., min_length=1, max_length=6)  # 精确引用格列表，硬限 <= 6
    explosion_reason: str                # 爆发点/情绪张力说明
    suggested_bgm_mood: Literal["tension", "action", "emotional", "epic"] = "tension"

class AnalysisDimension(BaseModel):
    dim_id: str                          # 例："dim_01"
    heading: str                         # 观点大字卡主标题
    thesis: str                          # 深度拆解论点
    evidence_panel_keys: list[str] = Field(default_factory=list)  # 可用于批注放大或跨话对比的证据格

class EditorialPlan(BaseModel):
    schema_version: str = "1.0"
    project_id: str
    core_thesis: str                     # 本期核心评析论点
    title_candidates: list[str] = Field(..., min_length=3, max_length=5)
    selected_title: str = ""             # 人工签核选定标题
    opening_hook: str                    # 开篇 15 秒倒叙强钩子大纲
    opening_hook_panel_keys: list[str] = Field(default_factory=list)
    highlight_clips: list[HighlightClipRange] = Field(..., min_length=1, max_length=4)
    analysis_dimensions: list[AnalysisDimension] = Field(..., min_length=2, max_length=5)
    omitted_plot_notes: list[str] = Field(default_factory=list)  # 主动删减的注水支线清单
    human_notes: str = ""                # 卡点 #1 人工补充吐槽或对比观点
    approved: bool = False               # 必须为 True 才允许进入 Scriptwriter
    approved_at: str = ""
```

### 2.3 `02_script/script.json` — `ProjectScript`（卡点 #2 交付物）

```python
VisualCardKind = Literal["title_card", "annotation_zoom", "split_compare", "raw_panel"]

class VisualDirective(BaseModel):
    kind: VisualCardKind
    panel_keys: list[str] = Field(default_factory=list)  # title_card 可空；raw_panel/annotation_zoom 必须 1 个；split_compare 必须 2 个
    card_headline: str = ""              # 观点大字卡主标题 / 对比图标题
    card_subtext: str = ""               # 副标题 / 批注锐评短句
    annotation_bbox: list[float] | None = None  # [x1, y1, x2, y2] in [0,1]，annotation_zoom 必填
    compare_labels: list[str] = Field(default_factory=list)     # split_compare 左右标签（长度 2）
    rendered_card_relpath: str = ""      # M3 预渲染后回填，相对 project_root

class ScriptBeat(BaseModel):
    beat_id: str                         # 例："b_001"
    section_id: str                      # 例："hook" / "dim_01" / "clip_01" / "outro"
    track: Literal["commentary", "clip_dialogue"]
    audio_scene: Literal["analysis_dry", "drama_clip"]
    speaker: str                         # commentary 轨固定 "narrator"；clip_dialogue 轨为角色名
    narration_text: str = Field(..., min_length=2, max_length=160)  # 干净字幕文本（禁控制标签）
    tts_text: str = Field(..., min_length=2, max_length=240)        # 送 MiniMax 文本（可含停顿/SFX）
    emotion: Literal["neutral", "happy", "sad", "angry", "fearful", "disgusted", "surprised", "fluent"] = "neutral"
    emotion_instruction: str = ""        # 细粒度语气说明（纳入 TTS 缓存指纹）
    sound_effect: Literal["", "spacious_echo", "auditorium_echo", "lofi_telephone", "robotic"] = ""
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    visual: VisualDirective
    estimated_duration_ms: int = Field(default=3000, ge=300)        # M2 语速估算，M3 由真实 TTS 覆盖

class ProjectScript(BaseModel):
    schema_version: str = "1.0"
    project_id: str
    mode: ProjectMode = "deep_commentary"
    selected_title: str
    beats: list[ScriptBeat] = Field(..., min_length=1)
    script_content_hash: str = ""        # 所有 beats 核心内容的 SHA256，供渲染前一致性校验
```

### 2.4 `02_script/compliance_report.json` — `ComplianceReport`（卡点 #3 门禁）

```python
class ComplianceMetricResult(BaseModel):
    metric_id: Literal[
        "commentary_char_ratio",
        "unique_panel_quote_ratio",
        "max_consecutive_raw_panels",
        "visual_card_duration_ratio",
        "no_ending_spoiler",
    ]
    label: str
    actual_value: float | int | bool
    threshold_desc: str
    passed: bool
    details: str = ""

class ComplianceReport(BaseModel):
    schema_version: str = "1.0"
    project_id: str
    script_content_hash: str
    evaluated_at: str
    duration_source: Literal["estimated", "actual_tts"] = "estimated"
    metrics: list[ComplianceMetricResult]
    all_passed: bool
    quoted_panel_keys: list[str] = Field(default_factory=list)
    total_valid_source_panels: int = 0
    manual_override: bool = False        # 红灯人工强制放行开关
    override_reason: str = ""            # manual_override=True 时必须非空（>= 6 字）
```

### 2.5 `04_timeline/timeline.json` — `RenderTimeline`（M3 渲染契约）

```python
class BgmSegment(BaseModel):
    segment_id: str
    audio_scene: Literal["analysis_dry", "drama_clip"]
    bgm_relpath: str                     # 相对 assets 或 workspace 的路径
    start_ms: int = Field(..., ge=0)
    end_ms: int = Field(..., gt=0)
    target_gain_db: float = -18.0
    fade_in_ms: int = 600
    fade_out_ms: int = 600

class SfxPlacement(BaseModel):
    sfx_key: str
    audio_relpath: str
    at_ms: int = Field(..., ge=0)
    gain_db: float = -6.0

class TimelineBeatEntry(BaseModel):
    beat_id: str
    start_ms: int = Field(..., ge=0)
    end_ms: int = Field(..., gt=0)
    audio_scene: Literal["analysis_dry", "drama_clip"]
    visual_relpath: str                  # 预渲染卡片路径或原画相对路径
    visual_kind: VisualCardKind
    tts_audio_relpath: str               # 指向 _global_cache/tts/{fp}.wav（相对于 series_root）
    subtitle_text: str                   # 严格取自 beat.narration_text，绝不含控制标签

class RenderTimeline(BaseModel):
    schema_version: str = "1.0"
    project_id: str
    script_content_hash: str
    width: int = 1920
    height: int = 1080
    fps: int = 30
    total_duration_ms: int = Field(..., gt=0)
    beats: list[TimelineBeatEntry]
    bgm_segments: list[BgmSegment] = Field(default_factory=list)
    sfx_events: list[SfxPlacement] = Field(default_factory=list)
```

---

## 3. 全局 TTS 缓存指纹契约（`_global_cache/tts/`）

TTS 缓存键必须由以下**全部参数**规范 JSON 序列化后取 SHA256（前 32 位十六进制），杜绝旧版“改了情绪说明或语种却命中脏缓存”的缺陷：

```python
tts_cache_payload = {
    "provider": "minimax",
    "model": model,                          # "speech-2.8-hd"
    "voice_id": voice_id,
    "language": language,                    # 默认 "zh-CN"
    "tts_text": normalized_tts_text,         # 剥离内联 [sfx:...] 后的实际送音文本
    "emotion": emotion,
    "emotion_instruction": emotion_instruction,
    "sound_effect": sound_effect,
    "speed": round(speed, 2),
    "pitch": int(pitch),
}
```
