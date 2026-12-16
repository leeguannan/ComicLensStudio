# ComicLens Studio

ComicLens Studio 是一个 **16:9 横屏、模式 A（深度漫评）** 的漫画语料入库与评析视频工作台。

当前里程碑：**M4.5 — Web 全链路**。`comiclens serve` 单命令同时托管 FastAPI 后端与构建后的前端审核台，在浏览器中即可 **100% 完成**：导入漫画（网址抓取或拖拽上传 ZIP）→ 自动切图识图 → 新建选题 → 卡点 #1 签核 → 卡点 #2 精选精校与试听 → 配置双声场 BGM → 卡点 #3 合规红绿灯与草稿/终版下载。

## 环境

- Python >= 3.11
- Node.js >= 20（仅构建前端时需要）
- 核心依赖与开发依赖见 `backend/pyproject.toml`
- 渲染需要本机可用的 `ffmpeg` / `ffprobe`

## 快速开始（一键启动 Web 审核台）

```bash
# 1. 后端依赖（只需一次）
cd backend
pip install -e ".[dev]"

# 2. 构建前端静态产物 frontend/dist（只需一次，或前端改动后重建）
cd ../frontend
npm install
npm run build

# 3. 配置模型密钥（也可写入 backend/.env）
export DASHSCOPE_API_KEY="..."      # 百炼：planner / scriptwriter / VLM
export MINIMAX_API_KEY="..."        # MiniMax TTS
export MINIMAX_GROUP_ID="..."       # 可选

# 4. 单命令同时托管后端与前端
cd ../backend
comiclens serve                     # 默认 http://127.0.0.1:8123
```

打开 <http://127.0.0.1:8123> 即可使用完整审核台，无需另开前端 dev server。常用参数：

```bash
comiclens serve --host 127.0.0.1 --port 8123 --workspace ./workspace
```

`comiclens serve` 会自动寻找 `frontend/dist`（可用 `CLS_FRONTEND_DIST` 覆盖）；未构建前端时 API 仍可用，但页面会提示先执行 `npm run build`。

## 可选：命令行流程

```bash
cd backend
pytest -q

# 导入本地五话合成语料（每话一个子目录，目录名含话号）
comiclens ingest --series demo --source /path/to/local_series --episodes 1-5 --title "Demo"

# 验证全局复合键解析
comiclens resolve --series demo --panel ep003:p_002
```

运行时产物写入 `CLS_WORKSPACE`（默认 `./workspace`）下的 `<series_id>/`，所有持久化 JSON 只保存相对路径与全局复合键 `epNNN:p_MMM`。

## 文档

- [AGENTS.md](AGENTS.md)：仓库执行宪法与红线
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：双平面架构与数据流
- [docs/SCHEMAS_CONTRACT.md](docs/SCHEMAS_CONTRACT.md)：锁定数据契约
- [docs/milestones/M4.5_WEB_FULL_PIPELINE.md](docs/milestones/M4.5_WEB_FULL_PIPELINE.md)：M4.5 Web 全链路原子任务工单
