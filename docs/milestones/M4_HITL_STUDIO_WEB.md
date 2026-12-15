# MILESTONE M4 执行工单：M3 缺陷补丁 + 高杠杆 3 卡点 Web 审核台（Selective HITL）

> **前置条件**：必须先完成本工单第 0 节 **`M3-HOTFIX`**（修复 M3 逐行审查发现的 4 处隐蔽实坑并补齐回归用例），跑通 `cd backend && pytest -q` 全绿并单独 commit 后，再开始 `M4-T1` ~ `M4-T6`。  
> **里程碑目标**：落地 ComicLens Studio 的核心体验创新——**按需精审（Selective HITL）Web 审核台**（FastAPI + React 19 + Vite + Tailwind），让人工无需手改 JSON，在浏览器内 **15–25 分钟**完成卡点 #1（选题签核）→ 卡点 #2（仅审被选中的 15–30 格对照卡 + 单句试听 TTS）→ 卡点 #3（5 项合规红绿灯 + 草稿快审播放 + 一键终版 1080p 导出）。  
> **执行方式**：严格按 **`M3-HOTFIX` → `M4-T1` → `M4-T2` → `M4-T3` → `M4-T4` → `M4-T5` → `M4-T6`** 顺序逐个原子执行并独立 commit。

---

## M3-HOTFIX：修复 M3 审查发现的 4 处真实缺陷（必做前置）

### 目标文件
- `backend/src/comiclens/studio/visual_cards.py`
- `backend/src/comiclens/studio/renderer.py`
- `backend/src/comiclens/studio/tts_engine.py`
- `backend/src/comiclens/studio/timeline_builder.py`
- 对应回归单测文件（`test_m3_t1_visual_cards.py` / `test_m3_t3_tts_engine.py` / `test_m3_t4_timeline_subtitles.py` / `test_m3_t5_renderer.py`）

### 必须修复的 4 处缺陷
1. **【严重】`visual_cards.py::_render_annotation_zoom` 贴图顺序写反导致批注文字完全消失**：
   - 现状：先 `img.paste(strip, ..., strip)` 把空白半透明底条贴到 `img`，之后才 `strip_draw.text(...)` 往 `strip` 上写标题与锐评——导致所有 `annotation_zoom` 卡片右侧下方只有空黑条、没有任何文字！
   - 修复：必须先完成 `strip_draw.text(...)`（支持超长标题/副文案自动换行不裁切），**最后再** `img.paste(strip, ..., strip)`。
   - 回归单测：断言 `annotation_zoom` 产出 PNG 右下批注条区域内存在亮色文字像素（不能全为深底色）。
2. **【高优】`renderer.py::render_project` 门禁校验未实时重算 `script_content_hash`**：
   - 现状：`assert_export_allowed(report, script.script_content_hash)` 直接信任 `script.json` 里静态存着的旧字段；若人工直接改动了 `script.json` 台词或分镜却没跑 `audit`，可绕过 `StaleComplianceReportError`！
   - 修复：实时调用 `live_hash = compute_script_content_hash(script)`，校验 `assert_export_allowed(report, live_hash)`，并校验 `timeline.script_content_hash == live_hash`（不匹配则抛 `StaleComplianceReportError`）。
   - 回归单测：篡改落盘 `script.json` 某拍 `narration_text` 但保持文件内 `script_content_hash` 旧值，断言 `render_project(..., draft=False)` 抛出 `StaleComplianceReportError` 且 0 次调用 ffmpeg。
3. **【中优】`tts_engine.py` 多重内联音效重合、跨项目缓存串味与硬编码模型/语种/音高**：
   - 修复：
     1. 从 `AppConfig.tts` 读取 `model` 与 `language`，从 `CharacterVoiceEntry` 读取 `default_pitch`（不再硬编码 `"zh-CN"` / `DEFAULT_MODEL` / `0`）；
     2. `estimate_sfx_offset_ms` 必须传入当前 `sfx` 片段在 `sfx_parts` 中的位置索引，确保同一拍内出现多个 `[sfx:...]`（如句首 + 句尾）落在不同合理毫秒位置；
     3. `.meta.json` 缓存 `duration_ms` 与 `word_timings`，**不再把 `sfx_anchors` 写死进共享 WAV 缓存供他人直接复用**——无论缓存命中还是未命中，都按当前拍自己的 `sfx_parts` + `word_timings`/`duration_ms` 动态算 `sfx_anchors`，彻底杜绝跨项目音效串味。
   - 回归单测：同一拍含 2 个不同 `[sfx:...]` 断言偏移严格递增；项目 B 复用项目 A 相同台词但移除 `[sfx:...]` 时，命中 WAV 缓存且 `sfx_anchors == []`。
4. **【中优】`timeline_builder.py` 缺失卡片路径或 TTS 音频时未显式报错**：
   - 修复：非 `raw_panel` 拍若 `not beat.visual.rendered_card_relpath`，或 `tts_manifest` 找不到该 `beat.beat_id` 对应音频，必须立即抛出 `TimelineBuildError`（绝不拼出空路径）。

> Commit 格式：`fix(M3-HOTFIX): fix annotation card text paste order, live hash gate, tts sfx offsets and timeline validation`

---

## M4-T1：FastAPI 服务底座、安全媒体流代理与工作区/角色 API

### 目标产物
- `backend/pyproject.toml`（新增依赖：`fastapi>=0.111`, `uvicorn>=0.30`）
- `backend/src/comiclens/web/__init__.py`
- `backend/src/comiclens/web/server.py`（`create_app(workspace_root)` 工厂函数，CORS 配置，统一异常处理）
- `backend/src/comiclens/web/routes/__init__.py`
- `backend/src/comiclens/web/routes/workspace.py`
- `backend/tests/test_m4_t1_web_workspace.py`

### 规格要求
实现以下核心端点（**所有 JSON 响应严禁包含服务器本机绝对路径**）：
1. `GET /api/health` → `{"status": "ok", "version": "0.1.0"}`
2. `GET /api/series` → 扫描 `workspace_root` 下所有具备 `corpus/catalog.json` 的系列，返回系列列表（`series_id`, `series_title`, `episode_count`, `ingested_episodes`, `projects` 摘要列表，含每个项目的 `project_id`, `mode`, `source_episodes`, `plan_approved`, `compliance_passed`, `has_draft`, `has_final`）。
3. `GET /api/series/{series_id}/characters` & `PUT /api/series/{series_id}/characters`：读写 `corpus/characters.json`（完整 `CharacterRegistry` Pydantic 校验 + 原子落盘）。
4. `POST /api/series/{series_id}/projects`：创建新选题项目（调用 `init_project`，若传入 `promo_hook` 返回 `400/501` 明确提示仅支持 `deep_commentary`）。
5. `GET /api/media/{series_id}/{relpath:path}`：
   - **严格安全校验**：校验 `series_id` 合法性、`validate_relpath(relpath)`、以及 `(series_root / relpath).resolve().relative_to(series_root.resolve())`；越界或非法路径返回 `400`/`403`，不存在返回 `404`。
   - 使用 FastAPI `FileResponse` 返回图片（PNG/JPG/WebP）、WAV 音频与 MP4 视频（自动支持 HTTP `Range` 拖动播放）。

### 单元测试要求（`test_m4_t1_web_workspace.py`）
- 使用 FastAPI `TestClient` 测试健康检查、系列与项目列表、角色表更新落盘、创建项目、`promo_hook` 拦截；
- 测试 `/api/media/...` 正常读取原画/WAV/MP4，以及 `../etc/passwd`、绝对路径注入全部被 `400/403` 拦截；
- 校验所有 JSON 响应文本不含 `str(tmp_path)` 本机绝对路径。

---

## M4-T2：卡点 #1（选题签核）与卡点 #2（精选精校 + 单句 TTS 试听）API

### 目标产物
- `backend/src/comiclens/web/routes/editorial.py`
- `backend/tests/test_m4_t2_web_editorial.py`

### 规格要求
1. **卡点 #1 接口**：
   - `GET /api/projects/{series_id}/{project_id}/plan`：返回 `editorial_plan`（不存在返回 `404`）+ 项目基础配置 + 切片涉及分镜的 `/api/media/...` 缩略图映射表。
   - `POST /api/projects/{series_id}/{project_id}/plan/generate`：调用 `planner.generate_editorial_plan`（支持依赖注入 mock `llm_client` 便于单测）。
   - `PUT /api/projects/{series_id}/{project_id}/plan`：人工编辑核心论点、选定标题、切片 `panel_keys`、拆解维度与 `human_notes`（经 `EditorialPlan.model_validate` 严格校验后原子落盘；若修改了切片或核心论点可保持当前签核态或由前端显式调用签核）。
   - `POST /api/projects/{series_id}/{project_id}/plan/approve`：调用 `approve_editorial_plan` 完成卡点 #1 签核。
2. **卡点 #2 接口（Selective HITL 核心）**：
   - `GET /api/projects/{series_id}/{project_id}/script`：一次性返回：
     - `script`: `ProjectScript`
     - `compliance_report`: `ComplianceReport`
     - `focused_review_cards`: 来自 `extract_focused_review_cards()` 的精选对照卡列表（附 `image_url = f"/api/media/{series_id}/{card['image_relpath']}"`）
     - `hitl_stats`: `{"selected_panel_count": len(cards), "total_valid_panels": ..., "skipped_panel_count": ..., "skip_ratio": ...}`（让前端直观展示跳过 95%+ 无关格的减负效果！）
   - `POST /api/projects/{series_id}/{project_id}/script/generate`：未签核（`PlanNotApprovedError`）返回 **`409 Conflict`**；成功返回 `(script, compliance_report)`。
   - `PUT /api/projects/{series_id}/{project_id}/script`：保存人工精校后的 `ProjectScript`：
     - 严格执行 Pydantic 双文本隔离与相对路径校验（若 `narration_text` 含控制标签返回 `422`）；
     - 自动重算 `script_content_hash` 并保存 `script.json`；
     - **即时重跑 `ComplianceGuard`** 刷新 `compliance_report.json` 并随响应返回最新 5 项合规状态！
   - `POST /api/projects/{series_id}/{project_id}/beats/{beat_id}/preview-tts`：**单句试听 TTS**！
     - 支持请求体覆盖临时试听参数（`tts_text` / `speaker` / `emotion` / `emotion_instruction` / `sound_effect` / `speed`），走与 `tts_engine` 相同的 `_global_cache/tts/` 内容寻址缓存与音色路由；
     - 返回 `{"beat_id", "voice_id", "fingerprint", "duration_ms", "cache_hit", "audio_url": f"/api/media/{series_id}/_global_cache/tts/{fp}.wav"}`。

### 单元测试要求（`test_m4_t2_web_editorial.py`）
- 完整覆盖卡点 #1 生成 → 编辑 → 签核，及未签核调用 `script/generate` 返回 `409`；
- 覆盖卡点 #2 `GET script` 仅返回被引用的少数精选对照卡 + 准确 `hitl_stats`；
- 覆盖 `PUT script` 拦截含 `<#0.5#>` 的脏 `narration_text`（`422`），合法修改后实时刷新 `compliance_report`；
- 覆盖 `preview-tts` 首次合成（`cache_hit=False`）与二次同参数试听（`cache_hit=True`，0 次重复 TTS 调用），且返回的 `audio_url` 可通过 `/api/media/...` 真实下载 WAV。

---

## M4-T3：卡点 #3（合规放行 + 异步渲染任务队列 + SSE 进度）与 `comiclens serve`

### 目标产物
- `backend/src/comiclens/web/job_runner.py`
- `backend/src/comiclens/web/routes/render.py`
- `backend/src/comiclens/cli.py`（实现 `comiclens serve`，彻底清零占位命令）
- `backend/tests/test_m4_t3_web_render_and_jobs.py`

### 规格要求
1. **`web/job_runner.py`**：
   - 内存异步任务调度器（按 `project_id` 防同项目并发渲染冲突，不同项目可并行）；
   - 记录任务状态：`queued` / `running` / `succeeded` / `failed`、当前阶段 `stage`（`visual_cards` / `tts` / `timeline` / `render` / `done`）、进度百分比 `progress`（0–100）、日志事件列表、错误详情与产出摘要（`output_url`, `duration_ms`, `tts_cache_hit_rate`, `segment_cache_hit_rate`）。
2. **`web/routes/render.py`**：
   - `GET /api/projects/{series_id}/{project_id}/compliance`：实时返回最新 `ComplianceReport`（若落盘报告哈希与实时 `script.json` 不一致自动重新评估或标出 `stale=True`）。
   - `POST /api/projects/{series_id}/{project_id}/compliance/override`：提交 `{"override_reason": "..."}`（`<6` 字返回 `422`），调用 `apply_manual_override` 并原子落盘。
   - `POST /api/projects/{series_id}/{project_id}/render`：请求体 `{"mode": "draft" | "final", "bgm_analysis": ..., "bgm_drama": ...}`：
     - 当 `mode == "final"` 时，**提交任务前同步先校验 `assert_export_allowed(report, compute_script_content_hash(script))`**，红灯未放行直接返回 **`409 Conflict`**（附带失败指标列表）；
     - 放行或 `mode == "draft"` 时入队后台执行完整 M3 渲染链路，返回 `202 Accepted` + `job_id`。
   - `GET /api/jobs/{job_id}`：查询任务快照；
   - `GET /api/jobs/{job_id}/events`：标准 `text/event-stream` SSE 实时推送阶段状态直至任务终态关闭流；
   - `GET /api/projects/{series_id}/{project_id}/outputs`：返回 `draft` / `final` 就绪态、文件大小、更新时间及 `/api/media/...` 播放/下载 URL。
3. **`cli.py`**：
   - 实现 `comiclens serve --host 127.0.0.1 --port 8123 [--workspace <path>]` 启动 uvicorn 服务；
   - `PLACEHOLDER_COMMANDS` 清空（全部 M1–M4 CLI 子命令正式可用）。

### 单元测试要求（`test_m4_t3_web_render_and_jobs.py`）
- 红灯剧本 `POST render(mode="final")` 直接返回 `409`；`POST render(mode="draft")` 返回 `202` 并跑完任务；
- 提交 `<6` 字 override 理由返回 `422`；合法理由放行后 `POST render(mode="final")` 返回 `202`，`GET /api/jobs/{id}` 最终到达 `succeeded`，`GET /api/projects/.../outputs` 返回可访问的 `final.mp4` 相对媒体 URL；
- 验证 `GET /api/jobs/{id}/events` 返回 `text/event-stream` 且包含阶段推进事件；
- 验证 `build_parser()` 正确解析 `comiclens serve --port 8123`。

---

## M4-T4：轻量 React 19 前端工程骨架与 3 卡点工作台壳体（`frontend/`）

### 目标产物
- `frontend/package.json`、`frontend/tsconfig.json`、`frontend/vite.config.ts`、`frontend/index.html`
- `frontend/src/index.css`（Tailwind v4 `@import "tailwindcss";`）
- `frontend/src/types/api.ts`（严格对齐后端 Pydantic Schema 的 TypeScript 类型定义）
- `frontend/src/api/client.ts`（类型安全 Fetch 封装 + SSE 订阅封装）
- `frontend/src/App.tsx`（左侧系列/项目切换 + 顶部 3 卡点步骤条 + 轻量角色音色弹窗入口）

### 规格要求
- 技术栈：`React 19` + `TypeScript` + `Vite` + `Tailwind CSS v4` + `lucide-react`（零冗余重型 UI 框架）。
- `vite.config.ts` 配置开发代理：`/api` → `http://127.0.0.1:8123`（可通过 `VITE_API_ORIGIN` 覆盖）。
- 视觉与信息架构：专业深色剪辑台风格（`#0B0F17` 背景、清晰卡片边界与红/绿合规语义色，**无虚假遥测日志或无用装饰**）；顶部 3 卡点导航清晰显示：
  - `卡点 #1 选题与切片签核`（未签核显示待处理，已签核显示绿勾）
  - `卡点 #2 精选译文与双轨精校`（未签核时置灰提示先完成卡点 #1）
  - `卡点 #3 合规门禁与成片导出`（实时显示 5 项合规绿灯数，如 `5/5 通过` 或 `4/5 阻断`）
- 校验命令：`cd frontend && npm install && npx tsc --noEmit && npm run build` 必须 0 错误通过。

---

## M4-T5：卡点 #1（选题编辑器）与卡点 #2（精选对照精校台 + 单句试听）UI

### 目标产物
- `frontend/src/components/Gate1PlanView.tsx`
- `frontend/src/components/Gate2ScriptReviewView.tsx`
- `frontend/src/components/CharacterRegistryModal.tsx`

### 规格要求
1. **`Gate1PlanView.tsx`（目标耗时 ~3 分钟）**：
   - 未生成计划时提供「一键生成跨话选题计划」按钮；
   - 已生成时展示：
     - 备选标题单选卡 + 自定义标题输入框；
     - 核心评析论点与开篇 15 秒倒叙钩子编辑框；
     - 名场面高光切片卡片（展示切片标题、起止 `ep:panel` 缩略图预览、爆发原因、支持删减或微调 `panel_keys` 上限 6 格）；
     - 深度拆解维度列表 + 人工吐槽/对比观点补充框（`human_notes`）；
     - 底部操作栏：「保存草稿」+ 醒目主按钮「签核通过并生成双轨脚本」。
2. **`Gate2ScriptReviewView.tsx`（目标耗时 ~10 分钟，Selective HITL 核心界面）**：
   - 顶部减负横幅：清晰展示 `本次仅需精校 X 格 / 源话次共 Y 格（已自动跳过 Z%）` + 实时 5 项合规迷你红绿灯条 + 「保存全部修改并复算合规」按钮；
   - 左右分栏设计：
     - **左栏（精选原画对照卡，仅 15–30 格）**：每张卡并排展示原画图、`panel_key`、`original_text`（外文原文）、`translated_text`（意译），点击卡片自动滚动/筛选右侧引用该格的拍子；
     - **右栏（双轨拍子精校列表）**：清晰区分 `commentary`（分析干声·靛蓝标）与 `clip_dialogue`（戏剧切片·琥珀标），支持内联编辑：
       - `narration_text`（实时正则提示禁止输入 `<#...#>` / `[sfx:...]` 控制标签）；
       - `tts_text`（支持插入停顿标签如 `<#0.4#>` 与 `[sfx:whoosh]` 快捷按钮）；
       - `speaker`（切片轨下拉选择角色或自由输入）、`emotion`（MiniMax 8 情绪下拉）、`speed` 滑块；
       - 视觉指令文案（`card_headline` / `card_subtext`）；
       - **每拍内置「试听本句 TTS」按钮**：点击调用 `preview-tts`，原地用内置音频播放器播音，展示真实时长（ms）与缓存命中标记。
3. **`CharacterRegistryModal.tsx`**：轻量弹窗，可随时编辑全局角色名、别名、性别与 MiniMax `voice_id` 及多音字 `pronunciation_overrides`。

---

## M4-T6：卡点 #3（合规红绿灯 + 草稿播放器 + 终版导出）与全栈端到端验收

### 目标产物
- `frontend/src/components/Gate3ComplianceExportView.tsx`
- `frontend/src/App.tsx`（完成三卡点联调接入）
- `backend/tests/test_m4_t6_studio_flow_e2e.py`（模拟前端完整 3 卡点交互全链路 API 回归）

### 规格要求
1. **`Gate3ComplianceExportView.tsx`（目标耗时 ~5 分钟）**：
   - **5 项硬合规指标仪表盘**：5 张高对比指标卡（`commentary_char_ratio`、`unique_panel_quote_ratio`、`max_consecutive_raw_panels`、`visual_card_duration_ratio`、`no_ending_spoiler`），展示实测值、阈值、明细与绿灯/红灯徽章，标注时长口径（`estimated` 估算 / `actual_tts` 实测）；
   - **草稿快审区**：
     - 「渲染草稿快审版（540p @ 15fps）」按钮（红灯也可点击）+ SSE 实时阶段进度条；
     - 内置 16:9 `<video controls>` 播放器直接播放 `draft.mp4`，检查“旁白 ⇄ 切片”的听觉反差与节奏；
   - **终版导出门禁区**：
     - 5 项全绿时直接亮起「导出终版 1080p 成片（-14 LUFS）」主按钮；
     - 存在红灯时默认禁用终版导出按钮，展示「人工审核强制放行」折叠区：输入 $\ge 6$ 字理由提交 `override` 后解锁终版导出；
     - 终版渲染完成后提供直接播放与 `final.mp4` 下载按钮，并展示 TTS/段缓存命中率统计。
2. **全栈静态与后端回归验收**：
   - 后端：`cd backend && pytest -q` 100% 全绿（含 M1 + M2 + M3 + M4 全部测试）；
   - 前端：`cd frontend && npx tsc --noEmit && npm run build` 0 报错产出 `frontend/dist/`。

---

## M4 验收清单（完成后提交给架构师审查）

- [ ] `M3-HOTFIX` 4 处缺陷全部修复并补齐对应回归单测
- [ ] `cd backend && pytest -q` 全量测试 100% 通过（0 failed / 0 error）
- [ ] `cd frontend && npx tsc --noEmit && npm run build` 0 报错通过
- [ ] 所有 FastAPI 端点均无本机绝对路径泄露，媒体接口严格防目录穿越
- [ ] `comiclens serve` 正常启动，且在浏览器实测走通 3 卡点核心页面无控制台报错（附启动与构建摘要）
