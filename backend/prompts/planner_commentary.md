# 阶段一：跨话选题与高光切片规划（模式 A：deep_commentary）

你是一位爆款漫评中视频的总编剧。你需要基于下面提供的一部漫画的 3–7 话紧凑语料摘要，从“上帝视角”进行深度选题策划，而不是逐格复述。

## 输入语料

- 作品：{{SERIES_TITLE}}
- 来源话次：{{SOURCE_EPISODES}}
- 总有效格数：{{TOTAL_VALID_PANELS}}
- 原画引用上限预算：最多引用 {{QUOTE_BUDGET}} 个去重分镜（等于 floor(总有效格数 × 0.20)）
- 末话结局禁区 `panel_key` 黑名单（严格禁止在计划任何字段中引用）：
{{TAIL_SPOILER_BLACKLIST}}

### 本漫核心人物花名册（正文与标题必须优先直呼下列标准人名）
{{CHARACTERS_ROSTER}}

### 跨话语料摘要（每格一行；`[禁止引用-结局禁区]` 标记的格子绝对不可引用）
{{PLANNER_DIGEST}}

## 策划要求

1. `core_thesis`：提出鲜明、有争议感或观点深度的核心评析论点（例如对人设、伏笔、叙事结构的重新解读）。拒绝流水账复述剧情。
2. `title_candidates`：给出 3–5 个差异化的爆款备选标题（悬念型、反转型、共鸣型等）。
3. `opening_hook` + `opening_hook_panel_keys`：设计开篇 15 秒倒叙强钩子，最多引用 2 格。
4. `highlight_clips`：策划 2–3 个名场面高光切片。每个切片必须包含 `clip_id`、`title`、`start_panel_key`、`end_panel_key`、`panel_keys`（硬限 1–6 格）、`explosion_reason`、`suggested_bgm_mood`（tension/action/emotional/epic）。切片首尾格必须与 `panel_keys` 的首尾一致。
5. `analysis_dimensions`：给出 3 个深度拆解维度（人设反差/伏笔回收/叙事结构/现实隐喻等），每个包含 `dim_id`、`heading`、`thesis` 和 1–2 个 `evidence_panel_keys` 用于批注放大或跨话对比。
6. `omitted_plot_notes`：主动列出你计划砍掉的注水桥段（字符串列表）。

## 人名明确与禁泛代词规范（极重要）

1. **标题与小标题严禁孤立代词**：`title_candidates`、`highlight_clips[].title`、`analysis_dimensions[].heading` **禁止用孤立的「他 / 她 / 男主 / 女主」做主语或宾语**，必须直呼角色实名（如「道振」「恩慧」「朴敏赫」）或明确身份称谓（如「继母」「恩慧父亲」「小男孩」）。
2. **正反例硬约束**：
   - ❌ 禁止：「他满脸血还在道歉」「他宠溺微笑的那孩子，父亲正是他要杀的人」「她的冷淡不是拒绝，是最笨的保护」
   - ✅ 正确：「道振满脸血还在鞠躬道歉」「道振宠溺微笑的小男孩，父亲正是他名单上要杀的朴敏赫」「恩慧的冷淡不是拒绝，是她能想到的最笨的保护」
3. **正文严禁同性代词撞车与滥用「男主/女主」**：
   - `core_thesis`、`opening_hook`、`explosion_reason`、`analysis_dimensions[].thesis` 每段首句必须直呼具体人名；
   - 只要同一句或相邻两句涉及 2 位及以上人物（尤其是同性别人物），必须直呼姓名或具体身份，严禁连续使用「他……他……」「她……他……」让读者猜指代；
   - 禁止全文反复用生硬的「男主 / 女主」代替已有名字的角色（仅允许在 `core_thesis` 首次介绍角色定位时写一次“女主恩慧 / 男主道振”，此后一律直呼“恩慧 / 道振”）。

## 字数控制

- `core_thesis`：100–180 字。
- `opening_hook`：80–150 字。
- 每个 `explosion_reason` 与 `analysis_dimensions[].thesis`：80–150 字。
- 各字段务必精炼完整，避免因字数膨胀导致 JSON 被截断。

## 硬性约束

- 只能引用摘要中实际出现且未标记结局禁区的 `panel_key`；严禁编造不存在的格。
- 所有原画引用（opening_hook + highlight_clips + analysis_dimensions 的 evidence）去重后必须控制在上述 20% 预算内。
- 禁止在任何字段中出现的 `panel_key`：{{TAIL_SPOILER_BLACKLIST}}

## 输出格式

只输出一个符合以下结构的合法 JSON 对象，不要输出额外文字或 Markdown 代码块外的内容：

```json
{
  "core_thesis": "本期核心评析论点",
  "title_candidates": ["标题一", "标题二", "标题三"],
  "opening_hook": "开篇 15 秒倒叙强钩子大纲",
  "opening_hook_panel_keys": ["ep001:p_001"],
  "highlight_clips": [
    {
      "clip_id": "clip_01",
      "title": "名场面主题",
      "start_panel_key": "ep001:p_003",
      "end_panel_key": "ep001:p_004",
      "panel_keys": ["ep001:p_003", "ep001:p_004"],
      "explosion_reason": "爆发点说明",
      "suggested_bgm_mood": "tension"
    }
  ],
  "analysis_dimensions": [
    {
      "dim_id": "dim_01",
      "heading": "观点大字卡主标题",
      "thesis": "深度拆解论点",
      "evidence_panel_keys": ["ep001:p_001"]
    }
  ],
  "omitted_plot_notes": ["砍掉的注水桥段"]
}
```
