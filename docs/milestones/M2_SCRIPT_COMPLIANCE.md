# MILESTONE M2 执行工单：跨话编剧与合规门禁（Planner + Scriptwriter + ComplianceGuard）

> **前置条件**：必须先完成 `M1-T6` 验收补丁（见本工单第 0 节 `M1-HOTFIX`），确保 `s3_vision.py` 超长格切片、角色参考注入与调用计数完全准确且全量单测全绿，再开始 `M2-T1` ~ `M2-T5`。  
> **里程碑目标**：打通平面二（`projects/{project_id}/`）的核心大脑——跨 3–7 话语料摘要压缩、阶段一选题与高光切片规划（卡点 #1）、阶段二双轨评析+多音色切片编剧（卡点 #2）、以及 5 项硬性合规门禁审计引擎（卡点 #3 数据底座），聚焦**模式 A（`deep_commentary`）**。  
> **执行方式**：DeepSeek Harness 严格按 **`M1-HOTFIX` → `M2-T1` → `M2-T2` → `M2-T3` → `M2-T4` → `M2-T5`** 顺序逐个执行，每完成一个原子任务运行 `cd backend && pytest -q` 全绿并提交一次独立 commit。

---

## M1-HOTFIX：修复 M1 验收发现的 3 处 `s3_vision.py` 缺陷（必做前置）

### 目标文件
- `backend/src/comiclens/corpus/s3_vision.py`
- `backend/tests/test_m1_t6_vision.py`

### 必须修复的 3 个缺陷
1. **多格批量分支绕过超长格切片**：
   - 现状：`extract_episode_vision()` 仅在 `len(group) == 1` 或回退时调用 `_extract_panel()`；正常 `batch_size > 1` 打包时，超长格会被直接压到 1280px 塞进批量请求，永远不触发 `slice_tall_panel()`。
   - 修复：将未命中缓存的 `misses` 拆分为两类——凡 `slice_tall_panel(root / panel.image_relpath)` 非空的超长格，**单独走 `_extract_panel()`**；其余普通格再按 `batch_size` 打包进批量调用。
2. **`_extract_panel()` 漏传 `characters_block`**：
   - 修复：为 `_extract_panel()` 增加 `characters_block: str = "（无参考名单）"` 参数，并在超长格切片调用与单格调用两处 `_build_messages(...)` 中透传 `_characters_block(characters)`。
3. **批量漏格回退分支 `stats.vlm_calls` 统计漏计**：
   - 现状：回退循环中写了 `if calls > 1: stats.vlm_calls += calls - 1`，导致单次补充调用（`calls == 1`）被漏计。
   - 修复：直接改为 `stats.vlm_calls += calls`。

### 补充回归用例（`test_m1_t6_vision.py`）
- 新增用例：构造包含「2 格普通图 + 1 格超长图（3600×800）」的同一话次，以默认 `batch_size=4` 跑 `extract_episode_vision`（带 `CharacterRegistry`），断言：
  1. 超长格确实触发切片并按切片数发起了多次 VLM 调用；
  2. 超长格与单格回退请求的 Prompt 中均包含 `CharacterRegistry` 角色名；
  3. 当批量响应漏掉 1 格触发单格回退时，`stats.vlm_calls == len(client.calls)` 严格一致。

> Commit 格式：`fix(M1-T6): slice tall panels in batch mode, pass character hints, and fix vlm_calls count`

---

## M2-T1：项目工作区管理与跨话语料摘要引擎（`project_store` & `corpus_digest`）

### 目标产物
- `backend/src/comiclens/studio/__init__.py`
- `backend/src/comiclens/studio/project_store.py`
- `backend/src/comiclens/studio/corpus_digest.py`
- `backend/tests/test_m2_t1_project_and_digest.py`

### 规格要求
1. **`project_store.py`**：
   - 项目目录路径约定：`series_root / "projects" / project_id`（校验 `project_id` 合法性，拒绝 `/`、`\`、`..`）。
   - 提供 `init_project(series_root, *, series_id, project_id, source_episodes, mode="deep_commentary", thresholds=None) -> ProjectConfig`：
     - 校验 `mode == "deep_commentary"`（若传入 `"promo_hook"` 抛出 `NotImplementedError("promo_hook 将在 v2 阶段实现")`）；
     - 校验 `source_episodes` 在 `corpus/catalog.json` 中存在且均具备 `panels.json` 与 `vision.json`；
     - 创建 `01_plan/`、`02_script/`、`03_visuals/cards/`、`04_timeline/`、`05_out/` 目录并原子写入 `project.json`。
   - 提供原子读写辅助：`load_project`、`save_editorial_plan` / `load_editorial_plan`、`save_script` / `load_script`、`save_compliance_report` / `load_compliance_report`。
   - 实现 `compute_script_content_hash(script: ProjectScript) -> str`：对所有 `beats` 的核心内容字段规范 JSON 序列化取 SHA256（64 位小写 hex）。
   - 实现确定性末话防剧透禁区计算：
     ```python
     def compute_tail_spoiler_keys(
         resolver: PanelResolver,
         source_episodes: Sequence[int],
         tail_ratio: float = 0.15,
     ) -> list[str]:
     ```
     规则：取 `last_ep = max(source_episodes)` 的全部有序有效格 `valid_panels = resolver.list_valid_panels([last_ep])`；若 `tail_ratio <= 0` 或 `valid_panels` 为空返回 `[]`；否则取末尾 `max(1, math.ceil(len(valid_panels) * tail_ratio))` 格的 `panel_key` 列表（保持顺序）。

2. **`corpus_digest.py`**：
   - `build_planner_digest(series_root, source_episodes, *, tail_ratio=0.15) -> PlannerDigest`：
     - 读取 `source_episodes` 全部话次的 `panels.json` 与 `vision.json`（仅保留 `is_valid == True` 格）；
     - 输出紧凑跨话文本摘要（每格一行：`[ep001:p_012|剧烈度4] 画面简述｜对白摘录`，末话禁区格显式打标 `[禁止引用-结局禁区]`）；
     - 汇总 `total_valid_panels`、`valid_panel_keys`（有序集合）、`tail_spoiler_keys`、`high_drama_panel_keys`（`dramatic_score >= 4` 且不在结局禁区内的候选爆发格）。
   - `build_scriptwriter_context(series_root, source_episodes, selected_panel_keys, *, tail_ratio=0.15) -> ScriptwriterContext`：
     - 为 `selected_panel_keys`（钩子 + 名场面切片 + 论点证据格）提供**完整识图详情**（含 `original_text`、`translated_text`、`speaker`、`emotion`、`key_focus_bbox`、`scene_summary`）；
     - 对其余非选中格仅提供分话剧情压缩脉络（大幅节约编剧上下文 Token）。

### 单元测试要求（`test_m2_t1_project_and_digest.py`）
- 验证 `init_project` 创建完整平面二目录、`project.json` 零绝对路径、`promo_hook` 抛出明确 `NotImplementedError`、非法 `project_id` 被拒绝；
- 验证 `compute_tail_spoiler_keys` 在 20 格、7 格、0 格及 `tail_ratio=0.15 / 0.0` 下的边界结果；
- 验证 `build_planner_digest` 正确剔除无效格、标注结局禁区与高爆发格，且输出字符串不含任何绝对路径；
- 验证 `compute_script_content_hash` 在任意 `beat.narration_text` 或 `visual.panel_keys` 变更时必然变化。

---

## M2-T2：5 项硬合规门禁引擎（`studio/compliance.py`）

### 目标产物
- `backend/src/comiclens/studio/compliance.py`
- `backend/tests/test_m2_t2_compliance_guard.py`

### 规格要求
实现 `ComplianceGuard` 类与独立函数接口：

1. **5 项硬指标确定性计算**（对应 `SCHEMAS_CONTRACT.md` `ComplianceReport`）：
   - **`commentary_char_ratio`**：
     - `commentary` 轨 `count_clean_chars(b.narration_text)` 之和 / 全部拍子 `count_clean_chars(b.narration_text)` 之和；
     - 达标条件：`ratio >= project.thresholds.min_commentary_char_ratio`（默认 `0.70`）。
   - **`unique_panel_quote_ratio`**：
     - 分子：所有 `b.visual.kind in {"raw_panel", "annotation_zoom", "split_compare"}` 引用的去重 `panel_key` 个数；
     - 分母：`len(resolver.list_valid_panels(project.source_episodes))`（若为 0 则直接判定失败）；
     - 达标条件：`ratio <= project.thresholds.max_unique_panel_quote_ratio`（默认 `0.20`）。
   - **`max_consecutive_raw_panels`**：
     - 遍历 `script.beats`：
       - 若 `b.visual.kind == "raw_panel"`：取 `pk = b.visual.panel_keys[0]`，若与上一拍不同则 `current_run += 1`（相邻多拍停留在同一张原画只计 1 格），更新 `max_run`；
       - 若 `b.visual.kind in {"title_card", "annotation_zoom", "split_compare"}`：视为视觉重构，`current_run = 0` 且重置 `last_raw_pk = None`；
     - 达标条件：`max_run <= project.thresholds.max_consecutive_raw_panels`（默认 `6`）。
   - **`visual_card_duration_ratio`**：
     - 支持 `actual_durations_ms: Mapping[str, int] | None = None`（M2 阶段传 `None` 使用 `b.estimated_duration_ms`，`duration_source="estimated"`；M3 阶段传真实 TTS 时长，`duration_source="actual_tts"`）；
     - 分子：`b.visual.kind in {"title_card", "annotation_zoom", "split_compare"}` 的时长之和；分母：全片总时长；
     - 达标条件：`ratio >= project.thresholds.min_visual_card_duration_ratio`（默认 `0.45`）。
   - **`no_ending_spoiler`**：
     - 计算 `forbidden = set(compute_tail_spoiler_keys(resolver, project.source_episodes, project.thresholds.ending_spoiler_tail_ratio))`；
     - 校验 `quoted_keys & forbidden` 为空；若非空，在 `details` 中精确列出违规的 `panel_key`。
2. **汇总与强阻断接口**：
   - `all_passed = all(m.passed for m in metrics)`；
   - `assert_export_allowed(report: ComplianceReport, current_script_hash: str) -> None`：
     - 若 `report.script_content_hash != current_script_hash`，抛出 `StaleComplianceReportError`；
     - 若 `not report.all_passed and not report.manual_override`，抛出 `ComplianceBlockedError`（附带失败指标列表）；
   - `apply_manual_override(report: ComplianceReport, reason: str) -> ComplianceReport`：校验理由不少于 6 字符后返回更新后的 `ComplianceReport`（持久化审计留痕）。
   - `format_compliance_dashboard(report: ComplianceReport) -> str`：输出清晰可读的 5 项红绿灯报告文本（供 CLI 打印）。

### 单元测试要求（`test_m2_t2_compliance_guard.py`）
- 构造 1 份完全合规剧本 → 5 项全绿、`all_passed == True`、`assert_export_allowed` 放行；
- **分别独立破坏 5 项中的每一项**（5 个独立用例：旁白占比 65%、原画引用 25%、连续 7 格 `raw_panel`、批注卡时长 40%、引用末话最后 15% 格）→ 断言对应单项精确标红、`all_passed == False`、`assert_export_allowed` 抛 `ComplianceBlockedError`；
- 验证中间插入 `annotation_zoom` 或 `title_card` 能正确重置连续原画计数；
- 验证 `apply_manual_override` 短理由（`<6` 字）被拒、合法理由后放行，但剧本被修改导致 `script_content_hash` 变化后仍抛 `StaleComplianceReportError` 阻断导出。

---

## M2-T3：阶段一跨话选题与高光切片规划器（`studio/planner.py`）

### 目标产物
- `backend/prompts/planner_commentary.md`
- `backend/src/comiclens/studio/planner.py`
- `backend/tests/test_m2_t3_planner.py`

### 规格要求
1. **Prompt 模板（`backend/prompts/planner_commentary.md`）**：
   - 明确身份为“爆款漫评中视频总编剧”，输入为 3–7 话紧凑语料摘要、总有效格数、原画引用上限预算（`floor(total_valid * 0.20)`）、以及明确列出的**末话结局禁区 `panel_key` 黑名单**。
   - 要求严格输出符合 `EditorialPlan` 结构的 JSON：
     - `core_thesis`（鲜明、有争议感或深度的核心评析论点，拒绝流水账复述）；
     - `title_candidates`（3–5 个差异化爆款备选标题）；
     - `opening_hook` + `opening_hook_panel_keys`（开篇 15 秒倒叙强钩子，最多 2 格）；
     - `highlight_clips`（2–3 个名场面高光切片，每个切片精确到 `panel_keys`，硬限 1–6 格，且总引用格数严控在 20% 预算内）；
     - `analysis_dimensions`（3 个深度拆解维度：人设反差/伏笔回收/叙事结构/现实隐喻等，每个附 1–2 个证据格用于批注放大或跨话对比）；
     - `omitted_plot_notes`（主动砍掉的注水桥段清单）。
2. **`studio/planner.py`**：
   - `generate_editorial_plan(client, *, series_root, project_id, config=None) -> EditorialPlan`：
     - 使用 `cfg.model.planner_model`（`qwen4-max`）与 `fallback_models=cfg.model.planner_fallbacks` 调用百炼；
     - 解析 JSON 后执行**确定性护栏校验**：
       1. 剔除/拦截任何不存在于 `source_episodes` 有效格中的幻觉 `panel_key`；
       2. 拦截任何落入 `tail_spoiler_keys` 的结局剧透格（若某切片过滤后为空或全部切片无效，抛出 `PlanValidationError`）；
       3. 若单个切片 `panel_keys > 6` 截断或拒绝（校验后 `len <= 6` 且 `start_panel_key == panel_keys[0]`、`end_panel_key == panel_keys[-1]`）；
       4. 强制设置 `approved = False`、`approved_at = ""`（AI 不得越过卡点 #1 自行签核）。
     - 原子写入 `01_plan/editorial_plan.json`。
   - `approve_editorial_plan(series_root, project_id, *, selected_title=None, title_index=0, human_notes=None) -> EditorialPlan`：
     - 人工卡点 #1 签核动作：写入选定标题、补充观点、`approved = True` 与 ISO UTC `approved_at` 并原子落盘。

### 单元测试要求（`test_m2_t3_planner.py`）
- Mock `BailianClient` 返回合规 JSON → 产出 `01_plan/editorial_plan.json`，通过 `EditorialPlan.model_validate`，`approved is False`；
- Mock 返回包含不存在的 `ep099:p_999` 或末话禁区格的响应 → 验证护栏精准剔除/拦截并确保最终落盘计划绝不含禁区剧透格；
- 验证 `planner_model` 与 `planner_fallbacks` 正确传入 `client.chat(...)`；
- 验证 `approve_editorial_plan` 正确持久化 `selected_title`、`human_notes` 与 `approved=True`。

---

## M2-T4：阶段二双轨评析与切片编剧器（`studio/scriptwriter.py`）

### 目标产物
- `backend/prompts/scriptwriter_commentary.md`
- `backend/src/comiclens/studio/scriptwriter.py`
- `backend/tests/test_m2_t4_scriptwriter.py`

### 规格要求
1. **卡点 #1 强阻断**：
   - `generate_script(...)` 开头必须加载 `01_plan/editorial_plan.json` 并校验 `plan.approved is True`；若未签核直接抛出 `PlanNotApprovedError`。
2. **Prompt 模板（`backend/prompts/scriptwriter_commentary.md`）**：
   - 目标成稿：**1400–1800 字**双轨脚本（`commentary` 原创观点旁白轨 $\ge 70\%$ + `clip_dialogue` 多音色名场面切片轨 $\le 30\%$），覆盖开篇 15s 钩子 → 深度拆解维度与名场面穿插 → 结尾悬念留白。
   - 明确指导视觉编排多样化：观点转折处必须使用 `title_card`、细节深挖必须使用 `annotation_zoom`（给出 `annotation_bbox`）、跨话伏笔对比使用 `split_compare`（2 格 + 2 个标签），避免连续堆砌超过 6 格 `raw_panel`。
   - 明确告知 `1 Beat = 1 Speaker`、双文本分离（`narration_text` 干净字幕、`tts_text` 允许 `<#0.4#>` 与 `[sfx:...]`）、以及 MiniMax 8 情绪枚举。
3. **`studio/scriptwriter.py`**：
   - 使用 `cfg.model.script_model`（`qwen3.7-plus`，降级 `["qwen-plus"]`）调用 `BailianClient`。
   - **后处理与不变量加固**：
     - `track == "commentary"` 强制归一化 `speaker = "narrator"`、`audio_scene = "analysis_dry"`；
     - `track == "clip_dialogue"` 强制 `audio_scene = "drama_clip"`，若 `speaker` 为空回退为 `"unknown"`；
     - **双文本隔离护栏**：若模型不慎在 `narration_text` 混入控制标签，自动把干净版留给 `narration_text`（绝不把 `tts_text` 回写 `narration_text`）；若 `tts_text` 为空则默认复制干净 `narration_text`；
     - 若 `visual.kind == "annotation_zoom"` 且模型漏填 `annotation_bbox`，优先回退取对应 `PanelVisionRecord.key_focus_bbox`，仍空则回退 `[0.15, 0.15, 0.85, 0.85]`；
     - 校验每个 `visual.panel_keys` 均在 `source_episodes` 有效格内（遇到幻觉格抛出 `ScriptValidationError`）；
     - 确定性估算 `estimated_duration_ms`（按干净字数 × 220ms / `speed` + 停顿缓冲，下限 800ms）；
     - 计算 `script_content_hash`，原子保存 `02_script/script.json`；
     - **自动执行 `ComplianceGuard`** 并原子保存 `02_script/compliance_report.json`，返回 `(ProjectScript, ComplianceReport)`。
4. **卡点 #2 按需精校数据提取（Selective HITL 核心接口）**：
   - 实现 `extract_focused_review_cards(series_root, project_id) -> list[dict[str, Any]]`：
     - 仅抽取本次 `script.json` 实际引用的去重分镜（通常 15–30 格），每张对照卡返回：`panel_key`、`image_relpath`、`original_text`（汇总气泡原文）、`translated_text`（汇总意译）、`scene_summary`、`key_focus_bbox`、以及引用该格的 `beat_ids` 列表。
     - 未被选中的其余 500+ 格绝不出现（为 M4 审核台卡点 #2 直接提供数据源）。

### 单元测试要求（`test_m2_t4_scriptwriter.py`）
- 未签核 `editorial_plan`（`approved=False`）调用 `generate_script` 必须抛 `PlanNotApprovedError`；
- Mock `BailianClient` 返回含 `title_card` / `annotation_zoom` / `split_compare` / `raw_panel` 且双轨穿插的剧本（刻意在某拍 `narration_text` 混入 `<#0.5#>` 测试隔离护栏）→ 验证落盘 `script.json` 干净、`tts_text` 保留标签、`script_content_hash` 匹配、`compliance_report.json` 同步生成且 5 项全绿；
- 验证 `extract_focused_review_cards` 在 50 格语料仅引用 8 格时，严格只返回 8 张对照卡且均包含 `original_text` 与相对 `image_relpath`（零绝对路径）。

---

## M2-T5：平面二 CLI 编排与 5 话端到端合规闭环测试（`cli.py`）

### 目标产物
- `backend/src/comiclens/cli.py`（补齐 `plan` / `approve-plan` / `script` / `audit` 子命令）
- `backend/tests/test_m2_t5_plan_script_compliance_e2e.py`

### 规格要求
在 `cli.py` 新增/实现以下子命令（`render` / `serve` 保持占位退出码 2）：
1. `comiclens plan --series <id> --project <pid> --episodes 1-5 [--workspace <path>]`
   - 若项目未初始化则自动 `init_project`，调用 `generate_editorial_plan`，打印论点、备选标题列表、切片区间与「请执行 approve-plan 签核」提示。
2. `comiclens approve-plan --series <id> --project <pid> [--title-index 0 | --title "..."] [--notes "..."] [--workspace <path>]`
   - 完成卡点 #1 签核并打印确认信息。
3. `comiclens script --series <id> --project <pid> [--workspace <path>]`
   - 未签核时返回非 0 并提示先执行 `approve-plan`；
   - 生成双轨脚本并**自动打印 5 项合规仪表盘报告**（即使合规红灯也不丢弃草稿脚本，方便人工精校，但明确标注红灯状态）。
4. `comiclens audit --series <id> --project <pid> [--override-reason "..."] [--workspace <path>]`
   - 重新计算 `script_content_hash` 并运行 `ComplianceGuard` 刷新 `compliance_report.json`，打印 5 项仪表盘；
   - 若传入 `--override-reason` 则在红灯状态下记录人工强制放行理由并回写报告；
   - 退出码约定：合规通过或已合法人工放行返回 `0`，红灯阻断返回 `1`。

### 单元测试要求（`test_m2_t5_plan_script_compliance_e2e.py`）
- **完整 5 话端到端测试（100 格语料 → 规划 → 阻断校验 → 签核 → 编剧 → 合规仪表盘 → 精校卡）**：
  1. 在 `tmp_path` 生成 5 话 × 20 格（共 100 有效格）的已完成入库语料；
  2. 运行 `comiclens plan` → 产出 `project.json` 与 `01_plan/editorial_plan.json`；
  3. 未签核直接运行 `comiclens script` → 退出码非 0 且提示未签核；
  4. 运行 `comiclens approve-plan --title-index 1 --notes "强调反转铺垫"` → `approved=True`；
  5. 运行 `comiclens script` → 产出 `02_script/script.json` 与 `02_script/compliance_report.json`，stdout 包含 5 项合规仪表盘且全部 `[PASS]`；
  6. 运行 `comiclens audit` → 退出码为 `0`；
  7. 全量扫描 `projects/` 下所有 JSON 文件，**绝对路径出现次数为 0**；
  8. 额外测试红灯场景：手动修改 `script.json` 破坏原画占比或引入结局剧透格 → `comiclens audit` 返回 `1` → 带 `--override-reason "人工核实该镜头仅作背景虚化"` 后 `comiclens audit` 返回 `0` 且理由落盘可查。

---

## M2 验收清单（完成后提交给架构师审查）

- [ ] `M1-HOTFIX` 3 处缺陷全部修复且补齐回归用例
- [ ] `cd backend && pytest -q` 全部 M1 + M2 测试 100% 通过（0 failed / 0 error）
- [ ] 附上一次完整 5 话模拟或真实语料执行 `plan → approve-plan → script → audit` 的 CLI 输出与 5 项合规仪表盘打印截图/文本
- [ ] `projects/` 下所有 JSON 经校验零绝对路径、双文本严格隔离
- [ ] 代码中零 `StoryBible` / `MoviePy` / `promo_hook` 提前越界实现
