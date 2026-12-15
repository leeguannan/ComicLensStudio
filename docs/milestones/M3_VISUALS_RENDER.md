# MILESTONE M3 执行工单：16:9 视觉批注卡与原生 FFmpeg 渲染闭环

> **前置条件**：M1 + M2 已全票验收通过（`M1-HOTFIX` 与 `M2-T1` ~ `M2-T5` 均已合入 `main`）。  
> **里程碑目标**：打通平面二后半程，端到端产出第一条真正可播、可发布的 **16:9 深度漫评成片**（含预渲染观点大字卡、红圈局部放大批注、跨话双格对比图、MiniMax 全局缓存多音色配音、`analysis_dry ⇄ drama_clip` 双声场 BGM 切换 + Sidechain Ducking + `-14 LUFS` 母带），并严格执行合规红绿灯终版导出阻断。  
> **执行方式**：DeepSeek Harness 严格按 **`M3-T1` → `M3-T2` → `M3-T3` → `M3-T4` → `M3-T5` → `M3-T6`** 顺序逐个执行，每完成一个原子任务运行 `cd backend && pytest -q` 全绿并提交一次独立 commit。

---

## 全局红线重申（M3 特别注意）

1. **严禁引入 MoviePy**：所有视频合成、运镜、混音、侧链压限与母带一律使用原生 `ffmpeg` / `ffprobe`。
2. **画幅锁定 16:9**：终版 `1920×1080 @ 30fps`（安全框 `1360×900`, `safe_top=36`, 底部字幕安全区 `y=945..1055`）；快审草稿 `960×540 @ 15fps`。
3. **严禁落盘绝对路径**：
   - `VisualDirective.rendered_card_relpath` 相对于 `project_root`（例：`03_visuals/cards/b_001_title_card_xxxx.png`）；
   - `RenderTimeline` 中的 `visual_relpath`、`tts_audio_relpath` 统一相对于 `series_root`（例：`projects/proj_xxx/03_visuals/cards/...`、`corpus/episodes/ep_001/02_panels/p_012.png`、`_global_cache/tts/xxxx.wav`）；`bgm_relpath` 与 `sfx_events[*].audio_relpath` 相对于 `backend/assets/` 或 `series_root`（绝不允许绝对路径）。
4. **严禁移植旧 `tts_qwen.py` / `tts_edge.py`**：TTS 仅支持 MiniMax `speech-2.8-hd`。
5. **合规门禁强阻断**：`--draft` 允许红灯渲染供卡点 #3 快审；`--final` 必须先通过 `assert_export_allowed(report, current_script_hash)`，红灯且无合法人工放行理由（`>=6` 字）或报告哈希过期时**强制阻断退出**。

---

## M3-T1：16:9 视觉批注卡预渲染引擎（`studio/visual_cards.py`）

### 目标产物
- `backend/src/comiclens/studio/visual_cards.py`
- `backend/tests/test_m3_t1_visual_cards.py`

### 规格要求
使用 **Pillow + OpenCV** 在时间轴组装前，为脚本中所有非 `raw_panel` 拍子预渲染 `1920×1080` RGB PNG 卡片至 `project_root / "03_visuals" / "cards"`：

1. **字体发现与回退（跨平台防崩溃）**：
   - 优先查找 `backend/assets/fonts/` 中随仓字体，其次按系统常见中文字体路径回退（macOS `PingFang`/`Hiragino`、Linux `NotoSansCJK`/`WenQuanYi`、Windows `msyh`/`simhei`），最终保底 `ImageFont.load_default()`，确保无头 CI 环境下绝不抛 `OSError`。
2. **3 种卡片视觉规格（全部输出精确 `1920×1080` PNG，主体排版严格位于 `y <= 936` 以避让底部字幕区）**：
   - **`title_card`（观点大字卡）**：
     - 杂志级深色底板（`#0E1117` + 柔和暗角/左侧强调竖条 `#E63946`）；
     - 顶部章节标签（如 `section_id` 或「核心论点」）、中央大号自动换行中文主标题（`card_headline`，若空回退 `beat.narration_text[:28]`）、下方辅文案（`card_subtext`）。
   - **`annotation_zoom`（红圈/红框局部放大批注图）**：
     - 通过 `PanelResolver.resolve_image(panel_keys[0])` 读取原画；
     - 左侧画区（约占宽 55%，`y=48..912`）：等比展示原画，外部轻微压暗，围绕归一化 `annotation_bbox=[x1, y1, x2, y2]` 绘制醒目红色高亮框/圆角框（`#FF3B30`，线宽 6px）；
     - 右侧画区（约占宽 38%）：裁切原画 `annotation_bbox` 区域并放大至右侧红框展区，绘制连接线指向原画焦点；右侧下方展示 `card_headline` 与 `card_subtext` 锐评批注条。
   - **`split_compare`（跨话双格对比图）**：
     - 通过 `PanelResolver` 读取 `panel_keys[0]` 与 `panel_keys[1]`；
     - 顶部标题条展示 `card_headline`；左右对称双画区（`y=120..880`）分别等比放置左右两格，配话次徽章（从 `parse_panel_key` 自动提取 `EP.001` / `EP.005`）与 `compare_labels[0]` / `compare_labels[1]` 对比标签，中间绘制垂直分隔线与 `VS` / 箭头标识。
3. **内容寻址文件名与幂等缓存**：
   - 文件名格式：`{beat_id}_{kind}_{content_hash8}.png`（哈希覆盖 `kind`、`panel_keys`、源图 sha256、`card_headline`、`card_subtext`、`annotation_bbox`、`compare_labels`）；已存在同哈希 PNG 时直接复用不重绘。
4. **编排函数**：
   - `render_project_visual_cards(series_root, project_id, *, resolver=None, force=False) -> ProjectScript`：
     - 遍历 `script.beats`，为所有 `kind in {"title_card", "annotation_zoom", "split_compare"}` 生成卡片，回填 `beat.visual.rendered_card_relpath = f"03_visuals/cards/{filename}"` 并原子保存 `script.json`（注意：回填 `rendered_card_relpath` 不应改变 `script.script_content_hash`）。

### 单元测试要求（`test_m3_t1_visual_cards.py`）
- 构造包含 `title_card`、`annotation_zoom`、`split_compare`（跨 `ep001` 与 `ep005`）和 `raw_panel` 的 4 拍剧本与合成原图；
- 校验 3 张生成 PNG 均存在、尺寸严格为 `(1920, 1080)`、非纯黑（方差 > 0）、且 `annotation_zoom` 画布中确实包含红色批注像素；
- 校验 `rendered_card_relpath` 为合法相对路径、`script_content_hash` 保持不变、二次运行幂等命中已有文件不重复改写 mtime。

---

## M3-T2：MiniMax `speech-2.8-hd` 多音色 Provider（`providers/tts_minimax.py`）

### 目标产物
- `backend/src/comiclens/providers/tts_base.py`
- `backend/src/comiclens/providers/tts_minimax.py`
- `backend/tests/test_m3_t2_tts_minimax.py`

### 规格要求
- 参考本机 `Webtoon2Video/backend/src/providers/{tts_base.py, tts_minimax.py}` 进行精准移植与精简：
  - `tts_base.py`：定义 `WordTiming(text, start_ms, end_ms)`、`TTSResult(audio_bytes, sample_rate, audio_format, duration_ms, word_timings, voice_id, model)`、`TTSClient` 协议与 `TTSError` / `TTSAuthError` / `TTSRateLimitError`。
  - `tts_minimax.py`：
    - 默认模型 `speech-2.8-hd`，默认旁白音色 `Chinese (Mandarin)_Radio_Host`，端点 `https://api.minimaxi.com/v1`，读取 `MINIMAX_API_KEY` 与可选 `MINIMAX_GROUP_ID`；
    - 支持 8 情绪归一化（`neutral/happy/sad/angry/fearful/disgusted/surprised/fluent`，将 `neutral` 按 MiniMax 接口约定处理）与 4 声场（`spacious_echo/auditorium_echo/lofi_telephone/robotic`）、语速（`0.5–2.0`）与音高（`-12–12`）钳制；
    - 接收 `emotion_instruction: str = ""` 与 `language: str = "zh-CN"` 参数（供上层完整纳入指纹并映射语言增强参数 `language_boost`）；
    - 保留十六进制音频解码、字幕时间戳解析（`parse_minimax_subtitles`）、以及 429/5xx 限流与重试机制；
    - 输出统一规范为 **WAV 字节**（若 MiniMax 返回 `wav` 直接解码，提供清晰格式配置 `format="wav"`，确保无外部解码依赖即可精确计算 WAV 时长）。
- **禁止事项**：严禁移植 `tts_qwen.py` 或 `tts_edge.py`。

### 单元测试要求（`test_m3_t2_tts_minimax.py`）
- 使用 `respx` 模拟 MiniMax T2A 接口：验证正常 hex WAV 解码与时长解析、字幕 `WordTiming` 解析、429 重试成功、致命错误码抛出明确异常、情绪与声场参数合法化校验。

---

## M3-T3：全局内容寻址多音色 TTS 调度引擎（`studio/tts_engine.py`）

### 目标产物
- `backend/src/comiclens/studio/tts_engine.py`
- `backend/tests/test_m3_t3_tts_engine.py`

### 规格要求
参考 `Webtoon2Video/backend/src/stages/s5_tts.py` 移植核心调度与内联音效对齐，并按双平面架构升级：

1. **全局内容寻址缓存（`_global_cache/tts/`）**：
   - 缓存路径：`series_root / "_global_cache" / "tts" / f"{fp}.wav"` 与 `f"{fp}.meta.json"`；
   - 指纹严格调用 `comiclens.core.schemas.compute_tts_cache_fingerprint(...)`（覆盖 `model`, `voice_id`, `language`, `tts_text`, `emotion`, `emotion_instruction`, `sound_effect`, `speed`, `pitch`）；
   - 跨项目共享：同一部漫画下项目 A 合成过的台词，项目 B 100% 零成本命中。
2. **多音色路由（严守 `1 Beat = 1 Speaker`）**：
   - `beat.track == "commentary"` → 使用 `CharacterRegistry.narrator_voice_id`（默认 `Chinese (Mandarin)_Radio_Host`）；
   - `beat.track == "clip_dialogue"` → 按 `canonical_name` 或 `aliases` 查 `CharacterRegistry`，若角色未配置 `voice_id`，则按 `gender`（`male` / `female` / `unknown`）使用稳定哈希从内置 MiniMax 常用中文音色池确定性分配，保证同一角色全片音色一致。
3. **双文本隔离与内联音效时间对齐**：
   - `CharacterRegistry.pronunciation_overrides` 仅作用于送音 `tts_text`，**严禁修改 `beat.narration_text`**；
   - 剥离 `[sfx:key]` 锚点后再送 MiniMax；根据返回的 `word_timings`（若无则按可发音字符占比估算）计算每条内联音效的相对偏移 `offset_ms`，存入 `.meta.json` 供时间轴落位。
4. **真实时长回流合规复算**：
   - 全部拍子合成完成后，提取 `actual_durations_ms = {beat_id: duration_ms}`，调用 `ComplianceGuard.evaluate(script, actual_durations_ms=actual_durations_ms)`，刷新 `02_script/compliance_report.json`（`duration_source="actual_tts"`）；若原报告已记录合法 `manual_override` 且 `script_content_hash` 未变，在仍存在红灯时保留审计放行记录（若复算后已全绿则清除 `manual_override`）。

### 单元测试要求（`test_m3_t3_tts_engine.py`）
- Mock `MiniMaxTTS` 写入有效内存 WAV（精确已知时长如 2500ms）：
  1. 首次合成 4 拍（2 拍旁白 + 2 拍不同角色切片）→ 校验音色路由正确、`_global_cache/tts/*.wav` 落盘、`compliance_report.json` 更新为 `duration_source="actual_tts"`；
  2. 第二次在同系列下新项目中复用相同台词 → **Mock TTS 调用次数为 0**（跨项目 100% 命中）；
  3. 仅修改某拍的 `emotion_instruction` 或 `language` → 指纹变化，仅重新合成该 1 拍；
  4. 含 `[sfx:whoosh]` 与多音字覆盖的拍子 → 验证 `narration_text` 丝毫未变、送音文本不含 `[sfx:whoosh]`、内联偏移 `offset_ms` 落在 `[0, duration_ms]` 内。

---

## M3-T4：16:9 全局时间轴与双声场 BGM 规划（`studio/timeline_builder.py` & `core/subtitle_render.py`）

### 目标产物
- `backend/assets/sfx/`（从本机 `Webtoon2Video/backend/assets/sfx/` 精选复制核心转场与情绪音效，至少包含 `whoosh.wav`、`page_turn.wav`、`tension_riser.wav`、`impact` / `slap.wav`、`sparkle_ding.wav` 等常用键，总体积保持精简）
- `backend/src/comiclens/core/subtitle_render.py`
- `backend/src/comiclens/studio/timeline_builder.py`
- `backend/tests/test_m3_t4_timeline_and_subtitles.py`

### 规格要求
1. **`core/subtitle_render.py`**：
   - 参考旧仓 `subtitle_render.py` 移植 ASS 字幕生成与 Pillow PNG 字幕渲染兜底，**全部参数锁定 16:9（`1920×1080`）**：
     - 底部安全字幕区 `y=945..1055`（单行/双行自动禁则断行，描边清晰高对比，绝不遮挡 `1360×900` 漫画区或视觉卡片主体）；
     - 字幕文本入参再次断言 `not has_control_tags(text)`。
2. **`studio/timeline_builder.py`**：
   - 实现 `build_timeline(series_root, project_id, tts_manifest, *, bgm_config=None) -> RenderTimeline`：
     - **相对路径统一口径**：
       - 若 `beat.visual.kind == "raw_panel"`：`visual_relpath` 取 `PanelResolver.resolve_record(pk).image_relpath`（相对 `series_root`）；
       - 若为视觉卡片：`visual_relpath = f"projects/{project_id}/{beat.visual.rendered_card_relpath}"`（相对 `series_root`）；
       - `tts_audio_relpath` 为相对 `series_root` 的 `_global_cache/tts/{fp}.wav`。
     - **节奏间隔**：同声场相邻拍间隔 `180ms`，`analysis_dry ⇄ drama_clip` 声场切换间隔 `380ms`，结尾留白 `500ms`。
     - **双声场 BGM 分段计划（`bgm_segments`）**：
       - 将连续相同 `audio_scene` 的拍子合并为一段 `BgmSegment`：
         - `analysis_dry`（分析干声轨）：目标增益 `-22.0 dB`，柔和交叉淡入淡出 `fade_in_ms=600, fade_out_ms=600`；
         - `drama_clip`（戏剧切片轨）：目标增益 `-16.0 dB`，增强听觉反差，`fade_in_ms=450, fade_out_ms=600`；
       - 若本地未配置外部 BGM 文件，允许传入/省略 `bgm_config`（未配置有效 BGM 文件时 `bgm_segments` 可为空列表，渲染器自动跳过 BGM 轨不报错）。
     - **转场与内联音效落位（`sfx_events`）**：
       - 每次发生 `analysis_dry ⇄ drama_clip` 切换时，在切换点前 `120ms` 自动插入转场音效（如 `whoosh` / `page_turn`，映射至 `assets/sfx/*.wav` 相对路径）；
       - 同步落位 `tts_engine` 产出的拍内 `[sfx:...]` 绝对时间点 `beat.start_ms + offset_ms`。
     - 原子保存至 `project_root / "04_timeline" / "timeline.json"`。

### 单元测试要求（`test_m3_t4_timeline_and_subtitles.py`）
- 验证 6 拍含 `analysis_dry → drama_clip → analysis_dry` 切换的剧本：
  1. `timeline.json` 通过 `RenderTimeline.model_validate`，零绝对路径；
  2. `bgm_segments` 准确拆出 3 段（增益 `-22.0` / `-16.0` / `-22.0`）；
  3. `sfx_events` 自动在 2 次声场切换点插入转场音效，且拍内 `[sfx:...]` 时间点计算准确；
  4. `subtitle_render` 生成的 ASS 文本与 Pillow PNG 字幕图（`1920×1080` RGBA）均不含控制标签且尺寸合法。

---

## M3-T5：原生 FFmpeg 渲染器与双声场母带（`studio/renderer.py`）

### 目标产物
- `backend/src/comiclens/studio/renderer.py`
- `backend/tests/test_m3_t5_renderer.py`

### 规格要求
参考本机 `Webtoon2Video/backend/src/stages/s7_renderer.py` 与 `s7_parts/{s7_filters.py, s7_audio_mix.py, s7_cache.py}` 移植精简，彻底去除 9:16 竖屏分支、旧门面代理与 `s3b_scenes` 耦合：

1. **合规终版门禁（硬红线）**：
   - `render_project(series_root, project_id, *, draft=False, ...)`：
     - `draft=True`：渲染 `05_out/draft.mp4`（`960×540 @ 15fps`, `libx264 -preset ultrafast -crf 28`，单遍快速混音），**允许合规红灯状态渲染**供卡点 #3 快审；
     - `draft=False`：渲染 `05_out/final.mp4`（`1920×1080 @ 30fps`, `libx264 -preset medium -crf 20`），**必须在调用任何 ffmpeg 前执行 `assert_export_allowed(compliance_report, script.script_content_hash)`**，不通过直接抛 `ComplianceBlockedError` / `StaleComplianceReportError`。
2. **16:9 画面滤镜链（原生 FFmpeg `filter_complex`）**：
   - `raw_panel`：等比缩放落入 `16:9` 安全框（终版 `1360×900` `top=36`，草稿等比折半 `680×450` `top=18`），置于 `#0E1117` 深色底板，支持轻微平滑推进呼吸感；
   - 预渲染视觉卡（`title_card` / `annotation_zoom` / `split_compare`）：整幅 `1920×1080`（草稿缩至 `960×540`）平滑呈现；
   - 字幕叠加：优先使用 `ass` 滤镜，若探测当前 `ffmpeg` 无 `libass` 自动回退 `core.subtitle_render` 生成透明 PNG 走 `overlay` 滤镜烧录。
3. **全局渲染段缓存（`_global_cache/segments/`）**：
   - 每拍渲染为独立视频段（`.mp4`），缓存键为 `sha256(visual_sha256 | duration_ms | subtitle_text | width | height | fps | visual_kind)[:32]`；
   - 仅修改 1 拍字幕或图片重渲时，其余拍子 100% 命中段缓存跳过编码；最后 `concat` 拼接全片视频流。
4. **双声场音频混音与 `-14 LUFS` 母带**：
   - 语音轨按时间轴 `adelay` 精准拼合；
   - 若存在 `bgm_segments`：按各段 `start_ms..end_ms`、`target_gain_db` 与 `afade` 拼接双声场 BGM 轨，并与语音轨执行 **`sidechaincompress` 侧链压限**（人声开口自动压低 BGM）；
   - 叠加 `sfx_events`；
   - `draft=False` 终版执行 **两遍 `loudnorm` 母带归一化至 `-14 LUFS`（`I=-14:TP=-1.5:LRA=11`）**，`draft=True` 跳过两遍测量直接快速混音。

### 单元测试要求（`test_m3_t5_renderer.py`）
- **快速单测（Mock `run_ffmpeg`）**：
  1. 红灯且无放行理由时，`draft=False` 抛出 `ComplianceBlockedError` 且 **0 次调用 ffmpeg**；同样条件下 `draft=True` 正常执行；
  2. 剧本修改导致 `compliance_report` 哈希过期时，`draft=False` 抛出 `StaleComplianceReportError`；
  3. 校验生成的 `filter_complex` 参数包含 `sidechaincompress`、`afade`、终版包含 `loudnorm` 与 `1920`/`1080`，草稿包含 `960`/`540` 与 `ultrafast`；
  4. 校验段缓存二次渲染命中计数（仅修改 1 拍时只重渲该 1 拍）。
- **真实 FFmpeg 测试（标记 `@pytest.mark.slow`，当本机无 `ffmpeg` 时 `pytest.skip`）**：
  - 使用 2 拍真实 PNG + 2 段合成正弦波 WAV + 1 段 BGM WAV，真实跑通 `draft=True` 与 `draft=False`；
  - 用 `ffprobe` 断言 `draft.mp4` 为 `960×540`、`final.mp4` 为 `1920×1080`，均含有效视频流 + 音频流且时长匹配预期。

---

## M3-T6：`comiclens render` CLI 闭环与全链路 E2E 测试（`cli.py`）

### 目标产物
- `backend/src/comiclens/cli.py`（实现 `render` 子命令，仅保留 `serve` 作为 M4 占位）
- `backend/tests/test_m3_t6_render_e2e.py`

### 规格要求
在 `cli.py` 实现 `comiclens render`：
```bash
comiclens render --series <id> --project <pid> (--draft | --final) \
  [--bgm-analysis <relpath_or_path>] [--bgm-drama <relpath_or_path>] \
  [--workspace <path>]
```
执行完整平面二后半程流水线：
1. `render_project_visual_cards(...)`（预渲染所有 `title_card` / `annotation_zoom` / `split_compare`）；
2. `synthesize_project_tts(...)`（MiniMax 全局缓存多音色配音 + 真实时长合规复算）；
3. `build_timeline(...)`（生成 `04_timeline/timeline.json` 与双声场 BGM/SFX 计划）；
4. `render_project(..., draft=...)`（草稿放行 / 终版强校验合规门禁）；
5. 控制台打印结构化汇总：模式（`draft` / `final`）、输出文件、成片时长、TTS 缓存命中率、渲染段缓存命中率与合规状态。

### 单元测试要求（`test_m3_t6_render_e2e.py`）
- **端到端闭环（已签核剧本 → 视觉卡 → Mock MiniMax TTS → 时间轴 → 渲染）**：
  1. 红灯剧本执行 `comiclens render --draft` 返回 `0` 并产出草稿；执行 `comiclens render --final` 返回非 `0` 且明确输出合规阻断原因；
  2. 合规绿灯剧本（或经 `comiclens audit --override-reason` 放行）执行 `comiclens render --final` 返回 `0`，验证 `03_visuals/cards/*.png`、`_global_cache/tts/*.wav`、`04_timeline/timeline.json`、`05_out/final.mp4` 全部齐备，且全项目 JSON 零绝对路径；
  3. 标记 `@pytest.mark.slow` 的真实 FFmpeg 端到端冒烟用例：实际产出可播 16:9 `final.mp4` 并由 `ffprobe` 验证音视频流与 `1920×1080` 分辨率。

---

## M3 验收清单（完成后提交给架构师审查）

- [ ] `cd backend && pytest -q` 全部快速测试 + 真实 FFmpeg `@pytest.mark.slow` 测试 100% 通过
- [ ] `comiclens render --draft` 与 `comiclens render --final` 均可跑通，红灯阻断 `--final` 实测有效
- [ ] 附上 `ffprobe` 对真实产出 `draft.mp4`（`960×540`）与 `final.mp4`（`1920×1080`）的流信息输出摘要
- [ ] 全仓零 `MoviePy`、零 `tts_qwen`/`tts_edge`、零落盘绝对路径
- [ ] `03_visuals/cards/` 实际产出 3 类卡片（观点大字卡、红圈局部放大、跨话双格对比图）
