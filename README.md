# ComicLens Studio

ComicLens Studio 是一个 **16:9 横屏、模式 A（深度漫评）** 的漫画语料入库与评析视频工作台。

当前里程碑：**M1 — 底座与语料引擎**。M1 打通 S0 目录 → S1 原图抓取/本地导入 → S2 智能切图 → S3 批量 VLM 识图（单格内容哈希缓存），并提供 `comiclens ingest` / `comiclens resolve` 两个 CLI 命令。

## 环境

- Python >= 3.11
- 核心依赖与开发依赖见 `backend/pyproject.toml`

## 快速开始

```bash
cd backend
pip install -e ".[dev]"
pytest -q

# 导入本地五话合成语料（每话一个子目录，目录名含话号）
comiclens ingest --series demo --source /path/to/local_series --episodes 1-5 --title "Demo"

# 验证全局复合键解析
comiclens resolve --series demo --panel ep003:p_002
```

运行时产物写入 `CLS_WORKSPACE`（默认 `./workspace`）下的 `<series_id>/corpus/`，所有持久化 JSON 只保存相对路径与全局复合键 `epNNN:p_MMM`。

## 文档

- [AGENTS.md](AGENTS.md)：仓库执行宪法与红线
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：双平面架构与数据流
- [docs/SCHEMAS_CONTRACT.md](docs/SCHEMAS_CONTRACT.md)：锁定数据契约
- [docs/milestones/M1_CORPUS_ENGINE.md](docs/milestones/M1_CORPUS_ENGINE.md)：M1 原子任务工单
