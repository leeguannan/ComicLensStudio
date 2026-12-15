# MILESTONE M1 执行工单：底座与语料引擎（Corpus Engine）

> **里程碑目标**：初始化全新独立仓库 `ComicLensStudio`，锁死全量 Pydantic v2 数据契约与全局 `PanelResolver`，完成平面一（S0 目录 → S1 抓取/导入 → S2 切图 → S3 批量识图与单格内容哈希缓存）的批量入库闭环。  
> **执行方式**：DeepSeek Harness 必须**严格按 `M1-T1` → `M1-T7` 顺序逐个执行**，每完成一个原子任务运行 `pytest -q` 全绿并单独 commit。

---

## M1-T1：项目骨架、依赖配置与核心工具（`io_utils` / `http_client` / `config`）

### 目标产物
- `README.md`、`.gitignore`、`.env.example`、`config.default.yaml`
- `backend/pyproject.toml`
- `backend/src/comiclens/__init__.py`
- `backend/src/comiclens/core/__init__.py`
- `backend/src/comiclens/core/io_utils.py`
- `backend/src/comiclens/core/http_client.py`
- `backend/src/comiclens/core/config.py`
- `backend/tests/conftest.py`
- `backend/tests/test_m1_t1_core_utils.py`

### 规格要求
1. **`backend/pyproject.toml`**：
   - 包名 `comiclens`，`requires-python = ">=3.11"`，采用 `src-layout`（`package-dir = {"" = "src"}`）。
   - 核心依赖：`httpx>=0.27`, `beautifulsoup4>=4.12`, `lxml>=5.2`, `pydantic>=2.7`, `pyyaml>=6.0`, `opencv-python-headless>=4.10`, `numpy>=1.26`, `pillow>=10.3`, `pysubs2>=1.7.0`。
   - Dev 依赖：`pytest>=8.2`, `pytest-xdist>=3.6`, `respx>=0.21`。
   - CLI 入口：`[project.scripts]` 中配置 `comiclens = "comiclens.cli:main"`。
2. **旧仓移植参考**：
   - `io_utils.py`：参考本机 `Webtoon2Video/backend/src/core/io_utils.py`，实现 `write_text_atomic` / `write_json_atomic`（临时文件同目录写入 + `os.replace`）。
   - `http_client.py`：参考 `Webtoon2Video/backend/src/core/http_client.py`，保留 `headers_for_url()`（自动派生 `webtoons.com` 与 `m.comic.naver.com` Referer）与 `build_client()`。
   - `config.py`：全新精简设计，仅保留 ComicLens 所需配置项：
     - `ModelConfig`：`vision_model="qwen3.7-plus"`、`planner_model="qwen4-max"`、`planner_fallbacks=["qwen3.8-max", "qwen3.7-plus", "qwen-plus"]`、`script_model="qwen3.7-plus"`、`bailian_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1"`。
     - `VideoConfig`：锁定 `width=1920`, `height=1080`, `fps=30`, `safe_width=1360`, `safe_height=900`, `safe_top=36`, `draft_width=960`, `draft_height=540`, `draft_fps=15`。
     - `TTSConfig`：`provider="minimax"`, `model="speech-2.8-hd"`, `narrator_voice_id="Chinese (Mandarin)_Radio_Host"`, `language="zh-CN"`。
     - `AppConfig`：支持从 `config.default.yaml` + `CLS_CONFIG` + 环境变量（`CLS_WORKSPACE`, `DASHSCOPE_API_KEY`, `MINIMAX_API_KEY`, `MINIMAX_GROUP_ID`）加载。
3. **禁止事项**：
   - 严禁把旧仓 `StoryBible` / 9:16 竖屏 / `tts_qwen` / `tts_edge` 配置搬进 `config.py`。

### 单元测试要求（`test_m1_t1_core_utils.py`）
- `write_json_atomic` 原子写入且在异常中断时不破坏原文件；
- `headers_for_url` 对 LINE WEBTOON 与 Naver Webtoon 正确派生 Referer；
- `load_config()` 正确加载 16:9 锁定参数、百炼与 MiniMax 默认模型，环境变量覆盖生效。

---

## M1-T2：全量 Pydantic v2 数据契约与全局 `PanelResolver`

### 目标产物
- `backend/src/comiclens/core/schemas.py`
- `backend/src/comiclens/core/panel_resolver.py`
- `backend/src/comiclens/core/normalize.py`
- `backend/tests/test_m1_t2_schemas_and_resolver.py`

### 规格要求
1. **`schemas.py`**：
   - **严格逐字实现 `docs/SCHEMAS_CONTRACT.md` 中的全部模型与校验规则**（Plane 1 + Plane 2 全量契约 + `compute_tts_cache_fingerprint`）。
   - 必须包含 3 条硬验证器：
     - `PanelKey` 格式校验（`^ep\d{3,}:p_\d{3,}$`）；
     - 相对路径强校验（拒绝 `/abs/path`、`~/foo`、`C:\foo`、`../escape`）；
     - `ScriptBeat.narration_text` 禁止控制标签校验（拒绝 `<#0.5#>`、`[sfx:boom]`）；
     - `ComplianceReport` 当 `manual_override=True` 时必须提供不少于 6 个字符的 `override_reason`。
2. **`panel_resolver.py`**：
   - 实现 `make_panel_key(episode_no: int, panel_index: int) -> str` 与 `parse_panel_key(key: str) -> tuple[int, int]`。
   - 实现 `PanelResolver(series_root: Path)`：
     - `resolve_image(panel_key: str) -> Path`：先查对应话次 `corpus/episodes/ep_{no:03d}/02_panels/panels.json` 中的 `image_relpath`，拼接 `series_root` 并验证解析后路径严格位于 `series_root` 内（防路径穿越）；若文件不存在抛出 `PanelNotFoundError`。
     - `resolve_record(panel_key: str) -> PanelRecord`
     - `resolve_vision(panel_key: str) -> PanelVisionRecord | None`
     - `list_valid_panels(episode_nos: Sequence[int]) -> list[PanelRecord]`（供 M2 合规分母与编剧读取）。
3. **`normalize.py`**：
   - 提供干净字数统计函数 `count_clean_chars(text: str) -> int`、控制标签检测 `has_control_tags(text: str) -> bool`、韩/日/英未翻译文本检测（参考旧仓 `s3_vision.py` 中 `contains_hangul`）。

### 单元测试要求（`test_m1_t2_schemas_and_resolver.py`）
- 验证绝对路径、路径穿越 `../`、非法 `panel_key`（如 `p_001` 或 `ep1:p_1`）、含 `<#0.5#>` 或 `[sfx:slap]` 的 `narration_text`、无理由的 `manual_override=True` 全部被 Pydantic 拒绝；
- 验证 `PanelResolver` 能跨 3 话正确解析 `ep001:p_002`、`ep003:p_010` 并正确统计 `list_valid_panels`（自动排除 `is_blank` / `is_ultra_thin` / `is_blacklisted`）；
- 验证 `compute_tts_cache_fingerprint` 修改 `emotion_instruction` 或 `language` 时哈希必然变化。

---

## M1-T3：百炼 LLM/VLM Provider 适配层（`providers/`）

### 目标产物
- `backend/src/comiclens/providers/__init__.py`
- `backend/src/comiclens/providers/llm_base.py`
- `backend/src/comiclens/providers/llm_bailian.py`
- `backend/src/comiclens/providers/image_utils.py`
- `backend/tests/test_m1_t3_providers_bailian.py`

### 规格要求
- 参考本机 `Webtoon2Video/backend/src/providers/{llm_base.py, llm_bailian.py, image_utils.py}` 进行精准移植与清理：
  - 保留 `ChatMessage`、`ContentPart`、`LLMResponse`、`parse_json_response`（容错剥离 Markdown JSON fence）；
  - 保留 `BailianClient` 的 `chat()` 异步调用、429/5xx 指数退避重试、thinking 参数不兼容自动回退、以及按模型候选链自动降级（例如 `qwen4-max` 未开通时自动降级 `qwen3.8-max` → `qwen3.7-plus` → `qwen-plus`）；
  - 保留 `encode_image_data_url` / `encode_pil_data_url`（长边压缩控制 + JPEG/PNG 编码）。
- 统一读取 `DASHSCOPE_API_KEY`，不引入任何非百炼的 LLM SDK。

### 单元测试要求（`test_m1_t3_providers_bailian.py`）
- 使用 `respx` 模拟百炼接口：验证正常 JSON 响应解析、Markdown 代码块包裹 JSON 解析、429 重试成功、主模型 404/未开通自动降级到候选模型；
- 验证本地 Pillow 合成图片正确编码为 data URL 且超宽/超高图自动缩放。

---

## M1-T4：语料目录与抓取引擎（`s0_catalog` & `s1_crawler`）

### 目标产物
- `backend/src/comiclens/corpus/__init__.py`
- `backend/src/comiclens/corpus/s0_catalog.py`
- `backend/src/comiclens/corpus/s1_crawler.py`
- `backend/tests/test_m1_t4_catalog_crawler.py`

### 规格要求
1. **`s0_catalog.py`**：
   - 参考旧仓 `s0_catalog.py`，保留 `parse_episode_selection("1-5,7")`、WEBTOON / Naver 目录页解析与 `import_local_catalog(local_dir, series_root, series_id, series_title)`。
   - **关键改造**：
     - 目录文件统一写入 `series_root / "corpus/catalog.json"`（符合 `SeriesCatalog` 契约）；
     - 本地导入时 `source_url` 仅记录逻辑标识（如 `"local://ep_001"`），严禁写入本机绝对路径；
     - 自动初始化空的 `corpus/characters.json`（若不存在）。
2. **`s1_crawler.py`**：
   - 参考旧仓 `s1_crawler.py`，保留图片 URL 解析、非漫画静态图过滤、魔数/Pillow 格式校验与断点续传跳过已存在文件。
   - **关键改造**：
     - 落盘目录为 `series_root / f"corpus/episodes/ep_{episode_no:03d}/01_raw"`；
     - 支持本地目录话次拷贝导入（`import_local_episode`）与远程多话并发抓取（`crawl_episodes`，带 `asyncio.Semaphore` 限流，不加单话串行锁）。

### 单元测试要求（`test_m1_t4_catalog_crawler.py`）
- `parse_episode_selection` 覆盖区间、逗号、去重、升序；
- 使用 `respx` 模拟目录页 + 话次页图片下载，验证 Referer 正确携带、损坏字节被拦截、二次运行跳过已下载文件；
- 验证本地多话文件夹导入后，`corpus/catalog.json` 零绝对路径且 `01_raw` 完整落盘。

---

## M1-T5：智能切图与资产过滤引擎（`s2_segmenter`）

### 目标产物
- `backend/assets/copyright_bumpers/`（从本机 `Webtoon2Video/backend/assets/` 复制片尾版权页黑名单模板）
- `backend/src/comiclens/corpus/s2_segmenter.py`
- `backend/tests/test_m1_t5_segmenter.py`

### 规格要求
- 参考旧仓 `Webtoon2Video/backend/src/stages/s2_segmenter.py`，完整保留以下重工能力：
  - 纵向长图无缝拼接（同宽缩放 + 重叠检测 `find_overlap`）；
  - 空白行检测 + Canny 边缘密度兜底切格（单格高度控制 `<= 2400px`）；
  - 空白格检测（`is_blank_panel`）、超薄条形格检测（`is_ultra_thin_panel_geometry`）、片尾版权页 dHash 黑名单检测（`is_blacklisted_bumper`）。
- **必须改造的关键点**：
  - 落盘位置：`series_root / f"corpus/episodes/ep_{episode_no:03d}/02_panels/"`；
  - 为每一格计算文件字节 `content_sha256`（64 位小写 hex）；
  - 写入 `panels.json`（严格符合 `EpisodePanelsManifest`），每格必须带全局键 `panel_key = f"ep{episode_no:03d}:p_{idx:03d}"` 和相对路径 `image_relpath = f"corpus/episodes/ep_{episode_no:03d}/02_panels/p_{idx:03d}.png"`；
  - 准确统计 `valid_panel_count`（剔除 `is_blank`、`is_ultra_thin`、`is_blacklisted`）。

### 单元测试要求（`test_m1_t5_segmenter.py`）
- 用 Pillow/NumPy 动态合成包含：2 格有效漫画画面 + 1 格纯白空白格 + 1 格超薄横条的多张竖向切片，跑通 `segment_episode`；
- 断言 `panels.json` 通过 `EpisodePanelsManifest.model_validate`、零绝对路径、`panel_key` 连续正确、`content_sha256` 与实际文件一致、空白与超薄标记准确、且可被 `PanelResolver` 正确解析。

---

## M1-T6：批量 VLM 识图与单格内容哈希缓存（`s3_vision`）

### 目标产物
- `backend/prompts/vision_extract_batch.md`
- `backend/src/comiclens/corpus/s3_vision.py`
- `backend/tests/test_m1_t6_vision.py`

### 规格要求
- 参考旧仓 `Webtoon2Video/backend/src/stages/s3_vision.py` 的核心识别逻辑：
  - 主力模型 `qwen3.7-plus`（走 `BailianClient`），支持多格批量打包请求；
  - 超长格自动纵向切片 `_slice_tall_panel` 防止识别丢失细节；
  - 气泡/独白/旁白框/拟声词分类，强制保留 `original_text`（外文原文）+ `translated_text`（中文意译）；
  - 额外要求 VLM 输出 `dramatic_score`（1–5，供 M2 Planner 快速锚定名场面）与可选 `key_focus_bbox`（`[x1, y1, x2, y2]`，供 M3 红圈局部放大批注）；
  - 保留韩/英/日文未翻译残留检测并记录在 `untranslated_warnings`。
- **必须改造的关键点（重点验收）**：
  1. **彻底剥离旧记忆闸门**：函数签名不接受 `StoryBible`，仅可选传入轻量 `CharacterRegistry`（把已有规范角色名注入 Prompt 减少译名漂移）。
  2. **单格内容哈希缓存**：
     - 缓存目录：`series_root / "_global_cache/vision/"`；
     - 缓存键：`sha256(f"{panel.content_sha256}|{vision_model}|{prompt_version}")[:32].json`；
     - 批量识图前先筛查缓存：已命中的格直接读取缓存组装结果，**仅将未命中缓存的格送入 VLM 批量调用**，调用成功后逐格回写缓存并原子落盘 `corpus/episodes/ep_NNN/03_vision/vision.json`。
  3. **自动跳过无效格**：`panels.json` 中 `is_valid == False`（空白/超薄/黑名单）的格不送 VLM。

### 单元测试要求（`test_m1_t6_vision.py`）
- 构造 4 格（含 1 格空白 + 3 格有效）假话次与 mock `BailianClient`：
  - 首次运行：仅 3 格有效格发起 VLM 调用，`vision.json` 通过 `EpisodeVisionManifest` 校验，保留 `original_text` 与 `dramatic_score`；
  - 第二次重跑同一话（哪怕删除 `vision.json`）：**mock VLM 调用次数必须为 0**（100% 命中 `_global_cache/vision/`）；
  - 修改其中 1 格图片像素导致 `content_sha256` 变更后重跑：**仅对该 1 格发起 VLM 调用**，其余 2 格继续命中缓存；
  - 检测 `translated_text` 残留韩文时准确写入 `untranslated_warnings`。

---

## M1-T7：语料批量入库编排器与 CLI（`corpus/pipeline.py` & `cli.py`）

### 目标产物
- `backend/src/comiclens/corpus/pipeline.py`
- `backend/src/comiclens/cli.py`
- `backend/tests/test_m1_t7_ingest_e2e.py`

### 规格要求
1. **`corpus/pipeline.py`**：
   - 实现 `ingest_episodes(series_root, series_id, episodes, ...)`：按多话并发/受控并发执行 `S1 → S2 → S3`，全部无话间串行锁阻塞，单话失败不破坏其他话次产物，返回结构化汇总报告（成功话次、总格数、有效格数、VLM 缓存命中数/新请求数、耗时）。
   - 更新 `corpus/catalog.json` 中各话的 `ingested_stages`。
2. **`cli.py`**：
   - 提供清晰子命令：
     - `comiclens ingest --series <id> --source <url_or_local_dir> --episodes 1-5 [--title <name>] [--workspace <path>]`
     - `comiclens resolve --series <id> --panel ep001:p_012 [--workspace <path>]`（快速验证全局复合键解析与查看该格识图信息）
   - 为后续里程碑预留占位提示（`plan` / `script` / `render` / `serve` 打印尚未在 M1 实现提示并退出码非 0）。

### 单元测试要求（`test_m1_t7_ingest_e2e.py`）
- **5 话端到端模拟闭环测试**：在 `tmp_path` 生成 5 话合成长图文件夹 → 通过 CLI / `ingest_episodes` 一条命令完成 `ep_001` ~ `ep_005` 全量入库（mock 百炼 VLM）→ 验证：
  1. 5 话 `01_raw` / `02_panels/panels.json` / `03_vision/vision.json` 与 `corpus/catalog.json`、`corpus/characters.json` 全部落盘；
  2. 全量扫描所有生成 `.json` 文件，**绝对路径出现次数为 0**；
  3. `comiclens resolve --series <id> --panel ep003:p_002` 正确解析路径与识图内容；
  4. 二次重跑 `comiclens ingest ... --episodes 1-5` 时，VLM 新增调用次数严格为 `0`。

---

## M1 验收清单（完成后提交给架构师审查）

- [ ] `git status` 干净，无 `workspace/`、`.env`、`__pycache__/` 杂项文件
- [ ] `cd backend && pytest -q` 全部测试通过（0 failed / 0 error）
- [ ] 本地使用至少 5 话真实或合成条漫运行 `comiclens ingest`，附上控制台输出摘要
- [ ] 所有 JSON 文件经校验不含任何绝对路径
- [ ] 代码中零 `StoryBible` / `bible_snapshots` / `MoviePy` / `tts_qwen` / `tts_edge` 残留
