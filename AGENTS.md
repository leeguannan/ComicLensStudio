# AGENTS.md — ComicLens Studio 研发 Agent 执行宪法

> **适用对象**：所有在本仓库执行开发的编码 Agent（DeepSeek Harness / DeepSeek / MiniMax 等）。  
> **前置必读**：开始任何编码任务前，必须先通读 `docs/ARCHITECTURE.md`、`docs/SCHEMAS_CONTRACT.md` 与当前里程碑工单（如 `docs/milestones/M1_CORPUS_ENGINE.md`）。

---

## 1. 核心架构红线（违反即验收退回）

1. **严禁落盘绝对路径**
   - 任何写入磁盘的 JSON（`catalog.json` / `panels.json` / `vision.json` / `editorial_plan.json` / `script.json` / `timeline.json` 等）中，禁止出现以 `/`、`~` 或 Windows 盘符开头的绝对路径。
   - 漫画分镜跨模块引用一律使用全局复合键 `epNNN:p_MMM`（例如 `ep001:p_012`），文件级引用一律使用**相对路径**（相对于 `series_root` 或 `project_root`）。
   - 所有路径类 Schema 字段必须通过 Pydantic `@field_validator` 强制校验 `not Path(v).is_absolute()`。

2. **严守双文本隔离（Subtitle vs TTS）**
   - `narration_text`（屏幕字幕文本）必须绝对干净，严禁出现任何停顿标签（`<#0.5#>`）、内联音效标签（`[sfx:...]`）、情绪/语气控制标签或同音替字。
   - `tts_text`（送 MiniMax TTS 文本）专用于承载停顿、发音修正与内联音效锚点。
   - 任何逻辑不得把 `tts_text` 回写到 `narration_text`。

3. **严守双平面解耦，禁止回流旧项目反模式**
   - **本机可读旧项目 `Webtoon2Video` 仅作为底层引擎移植参考源**，严禁照搬旧仓架构。
   - **明确禁止移植以下旧模块或概念**：
     - 禁止引入 `StoryBibleV2`、`bible_snapshots/`、`memory_draft.json`、`memory_audit.json` 或话末记忆确认闸门。
     - 禁止引入“按话串行互斥锁（`series_locks`）”阻塞多话语料入库。
     - 禁止引入 `s3b_scenes` 单话切幕、`s4_scriptwriter` 全格顺序解说覆盖、`s4b_calibrator`。
     - 禁止引入已废弃的 `tts_qwen.py` / `tts_edge.py`。
     - 禁止以 `episodes/ep_NNN/` 作为成片或剧本的聚合根；剧本/视觉卡/时间轴/成片一律归属 `projects/{project_id}/`。
     - 禁止做 `Webtoon2Video` 旧 `workspace/` 的兼容层或历史数据迁移代码。

4. **原生 FFmpeg 渲染，严禁引入 MoviePy**
   - 音视频合成与混音一律沿用原生 `ffmpeg` `filter_complex` + `ffprobe`，禁止在依赖或代码中引入 `moviepy`。
   - 画幅统一锁定 **16:9 横屏**：成片 `1920×1080 @ 30fps`（安全框 `1360×900`），快审草稿 `960×540 @ 15fps`。

5. **契约绝对锁定（Immutable Schemas）**
   - `backend/src/comiclens/core/schemas.py` 必须严格对齐 `docs/SCHEMAS_CONTRACT.md`。
   - 任何任务不得私自重命名、删减或更改已锁定字段的语义与类型；确需变更必须先向架构师提出申请，等待契约更新后再改代码。

6. **首期不做过度工程**
   - 模式范围：M1–M4 聚焦交付**模式 A（`deep_commentary` 深度漫评）**；模式 B（`promo_hook`）仅在枚举/配置字段预留扩展点，不得提前编写推文 Prompt、推文合规逻辑或口令水印。
   - 视觉与音频范围：M1–M4 不接入去气泡 Inpainting，不做同屏多轨人声重叠混音，保持 `1 Beat = 1 Speaker`。
   - 模型供应商锁定：**阿里云百炼（DashScope：`qwen3.7-plus` / `qwen4-max` 降级链）+ MiniMax（`speech-2.8-hd`）**，不接入其他厂商 SDK。

---

## 2. 单任务原子执行协议（Single-Task Rule）

DeepSeek Harness 每次只能执行里程碑文档中的 **1 个原子任务（如 `M1-T1`）**，遵循以下闭环：

1. **先读契约再动工**：确认本任务的输入文件、输出文件、参考旧仓源路径、禁止触碰的文件边界。
2. **最小范围改动**：每次只创建/修改本任务指定的 1–2 个核心模块 + 1 个对应单元测试文件（`backend/tests/test_<task>.py`）。
3. **原子写盘纪律**：所有 JSON / 文本落盘统一调用 `comiclens.core.io_utils.write_json_atomic` / `write_text_atomic`，禁止裸 `open(..., "w")` 直接写核心状态文件。
4. **零真实外部请求单测**：所有单元测试（除显式标记 `@pytest.mark.slow` 的真实 ffmpeg 测试外）必须使用 `respx` / `monkeypatch` / 本地合成测试图片（Pillow/OpenCV 内存生成），严禁在单测中发起外网 HTTP 或消耗真实 API Key。
5. **任务完成自检**：每个原子任务完成后必须运行：
   ```bash
   cd backend
   pytest -q
   ```
   确保新增用例与已有全部用例 100% 通过后，再按规范提交 commit。

---

## 3. 代码组织与命名规范

- **Python 版本**：`>= 3.11`，全部新文件顶部加 `from __future__ import annotations`。
- **包命名空间**：统一位于 `backend/src/comiclens/`（使用显式根包 `comiclens`，避免与本机旧仓 `core`/`stages` 导入冲突）：
  - `comiclens.core`：配置、Pydantic v2 Schema、PanelResolver、HTTP/IO 工具、文本规范化
  - `comiclens.providers`：百炼 LLM/VLM 客户端、MiniMax TTS 客户端、图片编码工具
  - `comiclens.corpus`：平面一（S0 目录解析、S1 抓取、S2 切图、S3 识图与单格哈希缓存）
  - `comiclens.studio`：平面二（Planner、Scriptwriter、ComplianceGuard、VisualCards、TTS、Timeline、Renderer）
  - `comiclens.web`：M4 FastAPI 审核台接口
- **CLI 命令**：统一入口为 `comiclens`（禁止使用 `cls`，避免与 Windows 清屏命令冲突）。
- **环境变量**：
  - 应用级：`CLS_WORKSPACE`、`CLS_CONFIG`、`CLS_HOST`、`CLS_PORT`
  - 供应商密钥：`DASHSCOPE_API_KEY`、`MINIMAX_API_KEY`、`MINIMAX_GROUP_ID`（严禁硬编码密钥或写入 `.env.example` 真实值）。

---

## 4. Git 提交与里程碑验收汇报格式

- **Commit 格式**：`feat(M1-T2): implement Pydantic v2 schemas and PanelResolver`
- **提交范围**：一个原子任务对应一次干净的 commit，禁止把 `workspace/` 运行产物、`.env`、`__pycache__/` 提交入库。
- **里程碑交付汇报（供架构师验收）**：
  完成一个里程碑全部任务并推送至 `https://github.com/leeguannan/ComicLensStudio.git` 后，必须输出如下验收报告：
  1. 本里程碑包含的 Commit SHA 列表与改动文件清单；
  2. `pytest -q` 完整执行结果（总用例数、通过数、耗时）；
  3. 端到端冒烟验证命令与真实输出摘要（如 M1 需展示 5 话入库后的 `catalog.json` / `panels.json` / `vision.json` 片段及 `PanelResolver` 解析结果）；
  4. 偏离项说明（若严格按规格实现则明确写“无偏离”）。
