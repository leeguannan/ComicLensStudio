# ARCHITECTURE.md — ComicLens Studio 技术架构总纲

> **版本**：v1.0（16:9 横屏 + 模式 A 深度漫评首发版）  
> **仓库**：`https://github.com/leeguannan/ComicLensStudio.git`  
> **定位**：将 3–7 话漫画的视觉与对白语料，低成本工业化加工为 6–8 分钟深度评析 16:9 中视频的一人生产工作台。

---

## 1. 顶层架构决策（Locked Decisions）

| 决策维度 | 锁定方案 | 说明 |
| :--- | :--- | :--- |
| **系统拓扑** | **双平面架构（Dual-Plane）** | Plane 1 `corpus/`（多话语料资产库，一次入库反复复用）与 Plane 2 `projects/`（多话聚合选题成片工厂）彻底解耦，共享 `_global_cache/` |
| **视频画幅** | **16:9 横屏锁定** | 终版 `1920×1080 @ 30fps`，漫画安全框 `1360×900`（`top=36`，底部留安全字幕区）；快审草稿 `960×540 @ 15fps` |
| **首发模式** | **模式 A（`deep_commentary`）** | Schema 预留 `promo_hook` 枚举位，但 M1–M4 聚焦模式 A 全链路与 5 项硬合规门禁 |
| **模型与配音栈** | **阿里云百炼 + MiniMax** | VLM 识图：`qwen3.7-plus`；跨话编剧：`qwen4-max`（降级链 `qwen3.8-max` → `qwen3.7-plus` → `qwen-plus`）；多音色 TTS：MiniMax `speech-2.8-hd` |
| **渲染底座** | **Pillow/OpenCV 预渲染 + 原生 FFmpeg** | 视觉批注卡预渲染为 PNG，音频双声场 BGM 切换 + Sidechain Ducking + `-14 LUFS` 两遍母带，严禁 MoviePy |
| **历史包袱处理** | **净室重建 + 外科移植** | 不兼容旧 `Webtoon2Video` 工作区，不保留 `StoryBible` 记忆闸门，只按需精准移植底层重工模块与静态音效/黑名单资产 |

---

## 2. 仓库代码目录结构

```text
ComicLensStudio/
├── AGENTS.md                                # Agent 执行宪法（红线与单任务协议）
├── README.md                                # 项目说明与快速开始
├── .env.example                             # 环境变量模板（严禁真实密钥）
├── .gitignore                               # 忽略 workspace/, .env, .venv/, dist/
├── config.default.yaml                      # 默认全局配置（模型、画幅、合规阈值、TTS 参数）
├── docs/
│   ├── ARCHITECTURE.md                      # 本文档
│   ├── SCHEMAS_CONTRACT.md                  # 锁死的 Pydantic v2 数据契约
│   ├── ROADMAP.md                           # M1–M5 全局迭代计划与验收矩阵
│   └── milestones/
│       ├── M1_CORPUS_ENGINE.md              # M1 原子任务工单（已就绪）
│       ├── M2_SCRIPT_COMPLIANCE.md          # M2 原子任务工单（M1 验收后发布）
│       ├── M3_VISUALS_RENDER.md             # M3 原子任务工单（M2 验收后发布）
│       └── M4_HITL_STUDIO_WEB.md            # M4 原子任务工单（M3 验收后发布）
├── backend/
│   ├── pyproject.toml                       # 包名 comiclens，CLI 入口 comiclens = "comiclens.cli:main"
│   ├── assets/                              # 从旧仓精选复制的静态素材
│   │   ├── copyright_bumpers/               # 片尾版权页 dHash 黑名单模板
│   │   ├── fonts/                           # 视觉批注卡与字幕中文字体
│   │   └── sfx/                             # 转场/情绪音效包（从 Webtoon2Video/backend/assets/sfx 复制）
│   ├── prompts/                             # 所有 LLM/VLM Prompt 模板（版本化管理）
│   │   ├── vision_extract_batch.md          # M1：S3 批量识图 Prompt（含 original_text 保留）
│   │   ├── planner_commentary.md            # M2：阶段一跨话选题与高光切片规划 Prompt
│   │   └── scriptwriter_commentary.md       # M2：阶段二双轨评析+切片脚本生成 Prompt
│   ├── src/comiclens/
│   │   ├── __init__.py
│   │   ├── cli.py                           # CLI 主入口（ingest / plan / script / render / serve）
│   │   ├── core/                            # 基础底座
│   │   │   ├── config.py                    # 全局配置与项目配置加载（16:9 + 模式阈值）
│   │   │   ├── schemas.py                   # 全量 Pydantic v2 数据契约（唯一真理源）
│   │   │   ├── panel_resolver.py            # 全局复合键 epNNN:p_MMM 解析器与越界防护
│   │   │   ├── io_utils.py                  # 原子写盘（write_json_atomic / write_text_atomic）
│   │   │   ├── http_client.py               # 抓取客户端（Webtoon / Naver Referer 自动派生）
│   │   │   ├── normalize.py                 # 文本清洗、双文本校验、音效键归一
│   │   │   └── subtitle_render.py           # ASS / Pillow 字幕渲染（M3）
│   │   ├── providers/                       # 模型适配器（仅百炼 + MiniMax）
│   │   │   ├── llm_base.py                  # ChatMessage / ContentPart / parse_json_response
│   │   │   ├── llm_bailian.py               # 百炼 DashScope 客户端（含自动降级与重试）
│   │   │   ├── image_utils.py               # 图片压缩与 data URL 编码
│   │   │   ├── tts_base.py                  # TTS 抽象与 WordTiming 结构
│   │   │   └── tts_minimax.py               # MiniMax speech-2.8-hd 多音色客户端（M3）
│   │   ├── corpus/                          # 【平面一：语料资产引擎】
│   │   │   ├── s0_catalog.py                # 远程目录抓取 + 本地文件夹批量导入
│   │   │   ├── s1_crawler.py                # 原图下载与格式校验（并发、断点续传）
│   │   │   ├── s2_segmenter.py              # 长图拼接、智能切格、空白/超薄/版权页过滤
│   │   │   ├── s3_vision.py                 # 批量 VLM 识图 + 超长格切片 + 单格内容哈希缓存
│   │   │   └── pipeline.py                  # 一键批量入库编排（ingest_episodes）
│   │   ├── studio/                          # 【平面二：选题成片工厂】
│   │   │   ├── planner.py                   # M2：c4a 跨话选题与切片规划器（产出卡点 #1）
│   │   │   ├── scriptwriter.py              # M2：c4b 双轨评析+切片编剧（产出卡点 #2）
│   │   │   ├── compliance.py                # M2：ComplianceGuard 5 项硬合规门禁引擎
│   │   │   ├── visual_cards.py              # M3：Pillow/OpenCV 预渲染视觉批注卡引擎
│   │   │   ├── tts_engine.py                # M3：全局缓存多音色 TTS 调度
│   │   │   ├── timeline_builder.py          # M3：16:9 全局时间轴与双声场 BGM 规划
│   │   │   └── renderer.py                  # M3：原生 FFmpeg 渲染（草稿快审 + 终版母带）
│   │   └── web/                             # M4：轻量 FastAPI 审核台 API
│   └── tests/                               # pytest 测试套件（按任务/模块组织）
└── frontend/                                # M4：React 19 + Vite + Tailwind 轻量 3 卡点审核台
```

---

## 3. 运行时工作区拓扑（Workspace Dual-Plane Topology）

运行时所有产物严格隔离在 `CLS_WORKSPACE`（默认 `./workspace`）下：

```text
workspace/
└── {series_id}/
    ├── corpus/                                  # 【平面一：作品语料资产库】（一次入库，反复复用）
    │   ├── catalog.json                         # SeriesCatalog（作品元数据、来源 URL、话次索引）
    │   ├── characters.json                      # CharacterRegistry（全局角色档案 + 别名 + MiniMax 音色绑定）
    │   └── episodes/
    │       └── ep_001/ ... ep_NNN/
    │           ├── 01_raw/                      # 原始图片切片（001.jpg ...）
    │           ├── 02_panels/
    │           │   ├── panels.json              # EpisodePanelsManifest（含相对路径、宽高、sha256、过滤标记）
    │           │   └── p_001.png ...
    │           └── 03_vision/
    │               └── vision.json              # EpisodeVisionManifest（含气泡 original_text + 意译 + 画面描述）
    │
    ├── projects/                                # 【平面二：选题成片工厂】（多话聚合、独立立项）
    │   └── {project_id}/                        # 例：proj_ep001_005_commentary
    │       ├── project.json                     # ProjectConfig（source_episodes, mode, aspect_ratio, thresholds）
    │       ├── 01_plan/
    │       │   └── editorial_plan.json          # 【卡点 #1】论点、备选标题、15s 钩子、名场面切片区间、签核态
    │       ├── 02_script/
    │       │   ├── script.json                  # 【卡点 #2】双轨脚本（commentary + clip_dialogue）+ 精选原画批注
    │       │   └── compliance_report.json       # 【卡点 #3】5 项硬合规审计报告（含人工强行放行审计留痕）
    │       ├── 03_visuals/
    │       │   └── cards/                       # 预渲染 1920x1080 PNG（title_card / annotation_zoom / split_compare）
    │       ├── 04_timeline/
    │       │   └── timeline.json                # 16:9 全局时间轴、字幕清单、双声场 audio_scene BGM 计划
    │       └── 05_out/
    │           ├── draft.mp4                    # 960x540 @ 15fps 快审草稿版
    │           └── final.mp4                    # 1920x1080 @ 30fps 终版成片（-14 LUFS）
    │
    └── _global_cache/                           # 【全局内容寻址缓存】（跨选题零成本复用）
        ├── vision/                              # {panel_sha256}_{model}_{prompt_ver}.json（防重跑烧 VLM Token）
        ├── tts/                                 # {tts_fingerprint}.wav + .meta.json（含 emotion_instruction + 语种）
        └── segments/                            # FFmpeg 渲染段缓存（按输入内容哈希寻址）
```

---

## 4. 旧项目（`Webtoon2Video` v4.87）资产外科移植与剥离清单

本地编码 Agent 可直接读取同机 `Webtoon2Video` 源码，但必须严格遵循下表执行**“取其底层精华、剥离单话耦合”**：

| 目标模块（ComicLensStudio） | 参考源（Webtoon2Video） | 处理策略 | 必须执行的关键改造 |
| :--- | :--- | :--- | :--- |
| `core/io_utils.py` | `backend/src/core/io_utils.py` | **直接移植** | 保留 `write_text_atomic` / `write_json_atomic` |
| `core/http_client.py` | `backend/src/core/http_client.py` | **直接移植** | 保留 WEBTOON 与 Naver (`headers_for_url`) Referer 派生和重试逻辑 |
| `core/panel_resolver.py` | `backend/src/core/panel_ids.py` | **重构升级** | 从单话 `p_012` 升级为跨话全局复合键 `ep001:p_012` 解析，内置相对路径与目录越界检查 |
| `providers/llm_base.py` & `llm_bailian.py` & `image_utils.py` | `backend/src/providers/{llm_base,llm_bailian,image_utils}.py` | **移植精简** | 保留 `BailianClient`、thinking 参数容错重试、模型降级链；移除对旧 `core.config` 冗余字段的依赖 |
| `corpus/s0_catalog.py` | `backend/src/stages/s0_catalog.py` | **移植改造** | 落盘位置改为 `corpus/catalog.json`；本地导入与远程抓取均写相对路径；移除旧 `index.json` 单话状态耦合 |
| `corpus/s1_crawler.py` | `backend/src/stages/s1_crawler.py` | **移植改造** | 目录定位函数 `raw_dir_for` 改为 `corpus/episodes/ep_{no:03d}/01_raw`；支持多话并发 |
| `corpus/s2_segmenter.py` | `backend/src/stages/s2_segmenter.py` | **移植改造** | **核心改造**：`panels.json` 严格写入相对路径 `image_relpath`、全局 `panel_key`（`ep001:p_012`）、`content_sha256`、`is_blank`、`is_ultra_thin`、`is_blacklisted`；保留 dHash 版权页黑名单与切格算法 |
| `corpus/s3_vision.py` | `backend/src/stages/s3_vision.py` | **移植 + 增强** | **核心改造**：① 彻底剥离 `StoryBible` 与记忆闸门参数（仅可选传入轻量 `CharacterRegistry` 辅助人名一致）；② 接入 `_global_cache/vision/` 单格内容哈希缓存；③ 保留 `qwen3.7-plus` 批量识图、超长格 `_slice_tall_panel` 切片、气泡 `original_text` 与韩文残留告警 |
| `studio/planner.py` & `scriptwriter.py` & `compliance.py` | *(无，彻底废弃旧 S3b/S4)* | **全新编写（M2）** | 跨话上帝视角两段式编剧 + 5 项硬合规门禁 |
| `studio/visual_cards.py` | *(无)* | **全新编写（M3）** | 16:9 观点大字卡、红圈局部放大、跨话双格对比图（Pillow + OpenCV） |
| `providers/tts_minimax.py` & `studio/tts_engine.py` | `providers/tts_minimax.py` + `stages/s5_tts.py` | **移植升级（M3）** | 缓存迁至 `_global_cache/tts/`；指纹补齐 `emotion_instruction` 与 `language`；保留 `1 Beat = 1 Speaker`、双文本隔离与内联音效时间对齐 |
| `studio/renderer.py` | `stages/s7_renderer.py` + `s7_parts/*` | **移植精简（M3）** | 锁定 16:9（`1920×1080`，安全框 `1360×900`）与草稿 `960×540@15fps`；移除 9:16 逻辑、旧门面代理与 `s3b_scenes`/`memory_draft` 校验；升级 `audio_scene` 双声场 BGM 交叉淡入与转场音效 |
| `memory*.py` / `s3b_scenes.py` / `s4_*` / `tts_qwen.py` / `tts_edge.py` | 旧仓对应文件 | **严禁移植** | 全部废弃，不得出现在新仓库 |

---

## 5. 关键数据流与人工审核卡点（Selective HITL）

```text
[Plane 1: 语料批量入库（全自动，零人工卡点）]
  comiclens ingest --series <id> --episodes 1-5
    └─▶ S0 Catalog ─▶ S1 Crawl (并发) ─▶ S2 Segment (相对路径+SHA256) ─▶ S3 Vision (单格哈希缓存)
          └─▶ 输出 corpus/episodes/ep_001..005/{02_panels,03_vision}

[Plane 2: 选题成片工厂（3 个高杠杆人工卡点，总耗时 15–25 分钟）]
  1. comiclens plan --series <id> --project <pid> --episodes 1-5
       └─▶ Planner 读取 5 话 vision.json 压缩摘要 ─▶ 产出 01_plan/editorial_plan.json
       └─▶ 【卡点 #1 选题签核 ~3min】人工选标题、微调切片区间与论点 ─▶ approved=true

  2. comiclens script --series <id> --project <pid>
       └─▶ Scriptwriter 读取已签核 plan + 选中区间完整 vision 详情
       └─▶ 产出 02_script/script.json (双轨) + 自动执行 ComplianceGuard ─▶ 02_script/compliance_report.json
       └─▶ 【卡点 #2 精选精校 ~10min】仅精校被选中的 15–30 格台词/说话人/情绪/观点卡文案（跳过其余 570 格）

  3. comiclens render --series <id> --project <pid> --draft
       └─▶ VisualCards (预渲染批注卡) ─▶ Global TTS Cache ─▶ Timeline (双声场 BGM) ─▶ FFmpeg Draft (960x540@15fps)
       └─▶ 【卡点 #3 合规红绿灯 + 草稿快审 ~5min】校验 5 项硬指标（红灯阻断默认终版导出，支持带理由强行放行）

  4. comiclens render --series <id> --project <pid> --final
       └─▶ 校验合规报告通过（或已签人工放行理由）─▶ 输出 05_out/final.mp4 (1920x1080@30fps, -14 LUFS)
```

---

## 6. 合规门禁硬指标定义（模式 A：`deep_commentary`）

`ComplianceGuard` 每次在脚本生成/人工修改保存/终版导出前确定性计算以下 5 项指标，任一不达标即 `passed = False`：

1. **原创评析旁白字数占比**（`commentary_char_ratio >= 0.70`）
   - 公式：`sum(len(clean(b.narration_text)) for b in beats if b.track == "commentary") / total_clean_chars`
2. **原画去重引用格数占比**（`unique_panel_quote_ratio <= 0.20`）
   - 公式：`len(distinct_quoted_panel_keys) / total_valid_panels_in_source_episodes`
   - 说明：分母剔除 `is_blank`、`is_ultra_thin`、`is_blacklisted` 格；分子统计所有 `visual.kind in {"raw_panel", "annotation_zoom", "split_compare"}` 引用的去重 `panel_key` 集合。
3. **单次名场面连续引用原画格数上限**（`max_consecutive_raw_panels <= 6`）
   - 说明：遍历时间顺序列，凡 `visual.kind == "raw_panel"` 连续出现（去重相邻重复格后）不得超过 6 格；插入 `title_card` / `annotation_zoom` / `split_compare` 视为视觉重构，重置连续计数。
4. **视觉批注 / 观点卡覆盖时长占比**（`visual_card_duration_ratio >= 0.45`）
   - 说明：`visual.kind in {"title_card", "annotation_zoom", "split_compare"}` 的拍子时长占全片总时长比例（M2 阶段按语速估算时长，M3 阶段按真实 TTS/时间轴时长精确复算）。
5. **结尾悬念留白校验**（`no_ending_spoiler_passed == True`）
   - 确定性硬校验：脚本引用到的所有 `panel_key` 不得落入 `source_episodes` **最后一话末尾 15% 有效格区间**（`tail_spoiler_zone`，可在 `project.json` 按需微调比例，默认 `0.15`），确保绝不剧透末话结局。
