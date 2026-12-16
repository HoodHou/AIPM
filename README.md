<div align="center">

# AIPM Hub

**面向人机协同的通用研发平台框架 · AI-Native R&D Platform Framework**

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.120%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![MCP Native](https://img.shields.io/badge/MCP-31%20Tools-6E56CF)](docs/mcp-tools.md)
[![Frontend](https://img.shields.io/badge/Web%20UI-Zero--Build%20ESM-F7DF1E?logo=javascript&logoColor=black)](UI-NOTES.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[设计理念](#为什么选择-aipm-hub) · [系统架构](#系统架构) · [核心能力](#核心能力全景) · [流转与边界](#工作项流转与负责人决策边界) · [快速开始](#快速开始) · [Agent 接入](#接入-agent-与命令行) · [配置与部署](#自定义配置) · [文档索引](#文档索引)

</div>

---

**AIPM Hub** 是一套面向人机协同的通用研发平台框架（AI-Native R&D Platform Framework）。它将版本规划、工作项流转、可复用管线、团队技能库与原生 **MCP（Model Context Protocol）** 协议整合在同一套业务规则下，让团队成员与各自的编码 Agent（Claude Code、Codex、Antigravity、Cursor 等）共享上下文、按规程领活交付，同时将关键决策权（确认草案、审核通过/退回、勾选发布、采纳经验与技能改动）明确留给负责人。

> [!IMPORTANT]
> **单一规则源，全链路可追溯**：网页工作台、31 个 MCP 工具与本机命令行全部走同一套领域服务与权限校验；每一次认领、上报、补丁提交、技能读取与审核决定都会记录操作人、入口来源（`web` / `mcp` / `cli` / `svn`）、Agent 名称与机器名。

---

## 为什么选择 AIPM Hub

当团队开始大规模使用多个编码 Agent 并行协作时，常见问题往往不是“模型写不出代码”，而是**任务上下文割裂、团队规范难以持续沉淀、改动审阅与发布失控**。AIPM Hub 针对这些痛点提供开箱即用的研发协作底座：

| 协作维度 | 零散使用 Agent 的常见痛点 | AIPM Hub 的人机协同方式 |
| --- | --- | --- |
| **任务上下文** | 需求散落在聊天记录里，换个会话或换个人就要从头复述 | 工作项结构化记录目标、输入、交付物、验收标准、依赖与历史动态；Agent 一键 `get_task` / `claim_task` 获取完整上下文 |
| **规范与经验传承** | 团队约定写在过时 Wiki 里，Agent 踩过的坑下次照样再踩 | 技能库与 **Skill Pack** 按标签/工种自动匹配并检查开工必读；步骤经验沉淀并经负责人采纳后，后续认领同一步时自动推送 |
| **跨 Agent 交接与审阅** | 只能靠贴长段文字或手动传文件，大补丁容易被模型截断损坏 | 本机客户端直接读取并上传 `.diff` 补丁与截图/视频附件（不经过模型上下文）；网页内置专业 diff 视图、画廊灯箱与审核问题看板 |
| **权限与发布控制** | 担心 Agent 越权改排期、擅自通过审核或误操作线上发布 | Agent 严格继承成员个人令牌权限，且**不暴露任何审批、确认、采纳、发布类写入工具**，所有关键闸口明确留给负责人 |
| **部署与定制** | 依赖重型前端构建链或硬编码团队私有概念，难以二次复用 | 后端单服务 + PostgreSQL，前端零构建原生 ESM，客户端仅依赖 Python 标准库并支持冷更新；平台名称与编号前缀环境变量一键定制 |

---

## 系统架构

```mermaid
flowchart TB
    subgraph Clients["多端入口（同一套身份与权限）"]
        Web["网页工作台（Zero-Build ESM）"]
        Agents["Agent 宿主（Claude Code / Codex / Antigravity / Cursor）"]
        CLI["本机 CLI（aipm tools / aipm call）"]
    end

    subgraph Bridge["本机零依赖客户端（client/）"]
        Launcher["launcher.py（冷更新 / SHA-256 校验）"]
        Aipm["aipm.py（MCP stdio 桥接 / 文件与 diff 直传）"]
        Hook["hook.py（可选工具调用过程计数）"]
    end

    subgraph Server["AIPM Hub 服务（FastAPI + MCP Server）"]
        REST["REST API（/api/v1/* · 73 条路由）"]
        MCP["MCP Streamable HTTP（/mcp · 31 个工具）"]
        Domain["统一领域引擎（planning / pipelines / skills / attachments / diffs）"]
        VCS["可选只读 Git / SVN 联动（vcs / git_vcs / svn / commits / merging）"]
    end

    subgraph Storage["数据与文件存储"]
        PG[("PostgreSQL 16（Alembic 0001–0021）")]
        SkillsDir[("技能库目录（skills/ · 指纹留底）")]
        MediaDir[("附件与媒体存储（归档后 7 天清理）")]
    end

    Web --> REST
    Agents --> Launcher
    CLI --> Launcher
    Agents -. "Streamable HTTP 直连" .-> MCP
    Launcher --> Aipm
    Hook -. "本地 JSONL 统计" .-> Aipm
    Aipm --> MCP
    Aipm -. "本机大文件/补丁直传" .-> REST
    REST --> Domain
    MCP --> Domain
    Domain --> VCS
    Domain --> PG
    Domain --> SkillsDir
    Domain --> MediaDir
```

---

## 核心能力全景

### 1. 版本规划与工作项工作台
- **完整版本生命周期**：支持 `版更（release）`、`热更（hotfix）`、`测试（test）`、`非版本内容（unversioned）` 四种类型；主流程涵盖 `规划中 → 开发中 → 冻结 → 验收中 → 已发布 → 已复盘`，支持切入 `阻塞中 / 已搁置 / 已取消`（须填原因并保留暂停前阶段以便恢复），并支持预期封板时间（`freezes_at`）与排期开关。
- **多视角高效排期**：版本页支持卡片、阶段看板、路线图与表格切换；工作项页支持表格、看板、按执行者/版本分组与时间线视角，并内置**主子任务树形折叠**、**可定制显示列**、**标签筛选**、**成员级常用视图**与 **Shift 批量多选（批量编辑/批量审核）**。
- **高效交互细节**：全局命令面板（`Ctrl+K` / `⌘K`）、工作项抽屉返回栈（`Alt+←`）、清单逐项翻看（`J` / `K`）、一键复制链接，以及「新版（`next`）」/「经典（`classic`）」双外观与自定义工作区主色/着色设置。

### 2. `.diff` 补丁审阅、富媒体附件与审核问题看板
- **专业补丁流转**：执行者或 Agent 可在进度上报、任务转交与最终交付时附带 `.diff` 补丁（客户端自动处理 UTF-8/BOM/UTF-16/GBK 与 LF 行尾，上限 200 KB），网页端提供行号高亮、展开折叠与下载视图。
- **富媒体附件直传**：支持网页拖拽/粘贴与 Agent 传本机路径直传图片、视频、Markdown、日志等文件（单文件上限 20 MB），内置图片完整性校验、内联画廊、灯箱缩放与视频 Range 分段流；工作项归档后默认保留 7 天并自动清理。
- **不退回原单的「审核问题」看板**：审核员发现衍生问题时无需退回原单，可直接基于原单挂出带截图与上下文的问题子项，在「问题」看板集中跟进修复。

### 3. 可复用生产管线、体检与经验闭环
- **并行步骤管线**：支持定义带前置依赖的 DAG 多步骤流程，套用后自动生成带依赖关系的子工作项；上级状态随步骤自动汇总，改排期/改标题/搁置自动联动未完成步骤。
- **版本留底与旧版恢复**：管线每次内容变更自动递增版本号并留底，可随时查看变更差异并将任意历史版本恢复为新版。
- **数据化体检与经验沉淀**：按步骤维度统计等待/执行/审核中位时长、退回/阻塞次数与技能读取覆盖率；执行中或交付时沉淀的经验经负责人采纳后，自动在后续成员或 Agent 认领同一步骤时推送。

### 4. 团队技能库与 Skill Pack 引擎
- **文件夹即技能**：每个技能对应 `skills/<name>/SKILL.md` 及可选参考文档、脚本与图片附件；修改文件即时生效，启动、读取、采纳与回滚均按内容指纹留底至数据库，可随时回看工作项当时读到的精确版本。
- **Skill Pack 自动匹配**：按标签和工种将常用规范打包为工作入口，明确开工必读项与拆解建议；未手动指定技能且唯一匹配时，认领自动挂载并在交付前检查 `skill_gaps`。
- **受控演进闭环**：Agent 可在交付时随 `submit_task` 或通过 `propose_skill` 发起技能改动与配图提案（带密钥泄漏拦截与坏图检测），由负责人在网页端对比差异后采纳、驳回或退回历史版本。

### 5. 原生 MCP 工具集与冷更新本机客户端
- **31 个原生 MCP 工具**：覆盖执行交付、规划协作、附件传达、版本与管线全流程，明确区分只读（16 个）与非破坏性写入（15 个）标注。
- **零依赖冷更新客户端**：`client/launcher.py` + `client/aipm.py` 仅使用 Python 标准库，启动时校验服务端 `manifest.json` 的来源、大小、SHA-256 与语法后原子缓存安装，会话内版本固定不漂移。

<details>
<summary><b>展开查看全部 31 个 MCP 工具速查</b></summary>

| 分组 | 工具列表 |
| --- | --- |
| **执行与交付（11）** | `platform_status` · `find_tasks` · `get_task` · `claim_task` · `update_task` · `list_tags` · `submit_task` · `propose_skill` · `find_skills` · `load_skill` · `hand_over_task` |
| **规划与协作（8）** | `create_task` · `edit_task` · `comment_task` · `propose_breakdown` · `change_task_state` · `get_overview` · `find_members` · `find_activity` |
| **附件传达（3）** | `upload_attachment` · `list_attachments` · `read_attachment` |
| **版本、提交与管线（9）** | `get_version` · `get_merge_list` · `find_commits` · `create_version` · `edit_version` · `get_pipeline` · `get_pipeline_health` · `save_pipeline` · `apply_pipeline` |

完整参数与返回说明见 [docs/mcp-tools.md](docs/mcp-tools.md)。

</details>

### 6. 可选只读 Git / SVN 联动
- **Git 只读联动（支持 SHA-1 与 SHA-256 仓库）**：配置 `AIPM_GIT_REPO`（本地仓库路径或远程 Git URL，远程自动在 `.local/git-mirror/` 维护只读 bare mirror，支持 SSH Key 与只读令牌文件）与 `AIPM_GIT_DEV`（默认 `main`）即可启用提交自动关联；再配置稳定分支 `AIPM_GIT_BASE`（如 `release`）即可在版本发布清单自动生成按序排列的 `git cherry-pick <sha>...` 合并指令与合并前风险预检（支持 `Depends:` / `Fixes:` trailer、同文件更早未合并提交、已 cherry-pick 剔除等）。不配 `AIPM_GIT_BASE` 时自动以轻量单分支模式运行。
- **SVN 只读联动**：配置 `AIPM_SVN_DEV` 与 `AIPM_SVN_BASE` 后自动启用，同样支持按 `<PREFIX>-<n>` 自动关联修订号、生成合并指令与 11 类合并前风险预检。

---

## 工作项流转与负责人决策边界

```mermaid
flowchart LR
    Draft["草案 (draft)"] -->|"负责人确认"| Todo["待认领 (todo)"]
    Todo -->|"成员 / Agent 认领"| Doing["进行中 (doing)"]
    Doing -->|"释放认领 / 转交"| Todo
    Doing -->|"成员 / Agent 交付"| Reviewing["待审核 (reviewing)"]
    Reviewing -->|"负责人退回（附原因）"| Todo
    Reviewing -->|"负责人通过"| Done["已完成 (done)"]
    Done -->|"负责人勾选并标记发布"| Live["已上线 (live)"]
    Todo -. "负责人搁置/放弃" .-> Paused["已搁置 / 已放弃"]
    Paused -. "负责人重新打开" .-> Todo
```

### 角色与权限矩阵

| 能力 | 管理员 (`admin`) | 管理者 (`manager`) | 执行者 (`member`) | 只读 (`viewer`) | Agent（MCP） |
| --- | :---: | :---: | :---: | :---: | :---: |
| 查看工作台、版本、工作项、技能与附件 | ✅ | ✅ | ✅ | ✅ | ✅ |
| 建单（派给自己/未指派）、认领、上报、转交、交付、传补丁/附件 | ✅ | ✅ | ✅ | — | ✅（继承所属成员） |
| 提拆解草案、记经验、提技能改动提案 | ✅ | ✅ | ✅ | — | ✅（继承所属成员） |
| 创建/编辑版本与管线、指定审核员、改派他人 | ✅ | ✅ | — | — | 仅管理者令牌可用 |
| **确认草案、审核通过/退回、勾选发布、标记发布** | ✅ 网页 | ✅ 网页 | — | — | ❌ 明确留给负责人 |
| **采纳经验、审批技能改动、退回技能旧版、管理 SVN 关联** | ✅ 网页 | ✅ 网页 | — | — | ❌ 明确留给负责人 |
| **成员管理与个人令牌签发/吊销** | ✅ 网页 | — | — | — | ❌ 明确留给管理员 |

---

## 快速开始

### 前置依赖
- **Python 3.12+**
- **[uv](https://docs.astral.sh/uv/)** 包管理工具
- **Docker**（本机启动会自动拉起 PostgreSQL 16 容器；也可通过 `AIPM_DATABASE_URL` 连接已有 PostgreSQL）

### 1. 一键启动本机环境

```bash
git clone https://github.com/HoodHou/AIPM.git
cd AIPM
uv sync --frozen
uv run --frozen python -m hub.local
```

首次启动会自动完成：
1. 启动本地 PostgreSQL 16 容器与持久化数据卷（监听 `127.0.0.1:15432`）。
2. 自动执行 Alembic 数据库迁移（`0001`–`0021`）。
3. 在 `.local/`（已加入 `.gitignore`）生成随机数据库密码和初始管理员令牌 `.local/token`。
4. 启动平台服务，默认监听 **`http://127.0.0.1:18765`**。

> [!TIP]
> - 健康与就绪检查：访问 `/health` 查看平台名称、编号前缀与版本；访问 `/ready` 返回 `{"database":"ready"}` 表示数据库已就绪。
> - 停止本地数据库：按 `Ctrl+C` 停止前台服务后，可运行 `uv run --frozen python -m hub.local stop-db`（数据卷保留，下次启动继续沿用）。

### 2. 首次登录与初始化

1. 浏览器打开 [http://127.0.0.1:18765](http://127.0.0.1:18765)，使用 `.local/token` 中的初始管理员令牌登录：
   ```powershell
   # Windows PowerShell 快速复制令牌到剪贴板
   Get-Content .local\token | Set-Clipboard
   ```
   ```bash
   # macOS 快速复制令牌到剪贴板
   pbcopy < .local/token
   ```
2. 进入 **「成员」** 页添加团队成员、分配角色并为每人签发个人令牌（仅签发时显示一次，库内仅存 SHA-256 摘要）。
3. 进入 **「版本」** 页新建版本并排入工作项；重复性多步骤流程可在 **「管线」** 页维护模板。
4. 进入 **「接入 Agent」** 页，一键复制安装提示词发给编码 Agent 完成配置。

---

## 接入 Agent 与命令行

### 方式一：一键提示词自动配置（推荐）
登录网页进入 **「接入 Agent」** 页，选择安装范围（当前工作区 / 本机全局）与宿主（自动识别 / Claude Code / Codex / Antigravity / Cursor），复制生成的提示词直接发给你的 Agent，它会自动保存个人令牌、安装固定入口并增量写入 MCP 配置（不覆盖已有 MCP，不把令牌写进仓库）。

### 方式二：命令行模式（CLI）
安装本机入口后，可在终端或脚本中直接调用全部 31 个工具（与 MCP 共用鉴权与审计留痕）：

```bash
# macOS / Linux
~/.aipm-hub/aipm tools
~/.aipm-hub/aipm tools get_task
~/.aipm-hub/aipm call get_task task=TASK-12 --pick "status,title"
~/.aipm-hub/aipm call submit_task --file deliver.json
```

```powershell
# Windows PowerShell
python "$env:USERPROFILE\.aipm-hub\launcher.py" tools
python "$env:USERPROFILE\.aipm-hub\launcher.py" call get_task task=TASK-12 --pick "status,title"
```

### 方式三：Streamable HTTP 直连
支持 Streamable HTTP 的宿主可直接连接 `<平台地址>/mcp`，请求头携带 `Authorization: Bearer <个人令牌>`。详细接入步骤、Antigravity 常驻规则与过程计数钩子请见 [本机 Agent 接入指南](docs/host-connections.md)。

---

## 自定义配置

所有 `AIPM_*` 配置均支持环境变量或仓库根目录下的 `.local/env`（环境变量优先），完整样例见 [deploy/env.example](deploy/env.example)：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `AIPM_PLATFORM_NAME` | `AIPM 研发平台` | 平台展示名称（同步用于网页标题、侧栏品牌、MCP 流程指令与自签证书） |
| `AIPM_ITEM_PREFIX` | `TASK` | 工作项编号前缀（1–16 位 ASCII 字母/数字且以字母开头，如 `PROJ` → `PROJ-12`） |
| `AIPM_DATABASE_URL` | 本机 Docker PG | 外部 PostgreSQL 连接串（`postgresql+psycopg://...`） |
| `AIPM_SKILLS_DIR` | 仓库 `skills/` | 技能库目录（生产部署建议外置到独立目录，避免升级代码冲突） |
| `AIPM_PUBLIC_URL` | 本机地址 | 团队部署对外地址（非本机监听时强制要求 HTTPS） |
| `AIPM_BIND` / `AIPM_PORT` | `127.0.0.1` / `18765` | 服务监听地址与端口 |
| `AIPM_TLS_CERT` / `AIPM_TLS_KEY` | 空 | HTTPS 服务器证书链与私钥路径（可用 `python -m scripts.make_cert` 生成内网自签证书） |
| `AIPM_BACKUP_DIR` | `.local/backups` | 自动备份输出目录（默认保留近 7 天且最多 7 份） |
| `AIPM_GIT_REPO` / `AIPM_GIT_DEV` / `AIPM_GIT_BASE` | 空 / `main` / 空 | 可选：只读 Git 仓库路径或远程 URL、开发分支及可选稳定分支（另支持 `AIPM_GIT_TOKEN_FILE`、`AIPM_GIT_SSH_KEY`） |
| `AIPM_SVN_DEV` / `AIPM_SVN_BASE` | 空 | 可选：SVN 开发分支与稳定分支 URL（仅只读查询；与 Git 同配时可用 `AIPM_VCS` 指定） |

<details>
<summary><b>展开查看项目目录结构</b></summary>

```text
.
├── hub/                   # FastAPI + SQLAlchemy 后端、MCP 工具与原生 ES 模块前端
│   ├── app.py             # HTTP / Web / MCP 总入口
│   ├── settings.py        # 平台名称与工作项编号前缀配置
│   ├── planning.py        # 版本、工作项、标签、审核与发布状态机
│   ├── pipelines.py       # 可复用管线、版本留底与体检
│   ├── skills.py          # 技能库读取、Skill Pack 与指纹留底
│   ├── skill_library.py   # 技能库巡检与元数据视图
│   ├── skill_changes.py   # 技能改动提案、差异审批与回滚
│   ├── attachments.py     # 附件存储、图片完整性校验与归档过期清理
│   ├── diffs.py           # .diff 补丁解析与存储
│   ├── presence.py        # Agent 在线连接与客户端版本追踪
│   ├── vcs.py             # 统一只读 VCS 选择器（Git / SVN）
│   ├── git_vcs.py         # 可选只读 Git 联动（本地目录/远程 bare mirror、SHA-1/SHA-256）
│   ├── svn.py             # 可选只读 SVN 联动
│   ├── commits.py         # Git / SVN 提交自动关联
│   ├── merging.py         # 版本合并清单（git cherry-pick / SVN 合并指令）与风险预检
│   ├── tools.py           # 31 个 MCP 工具注册与流程指令
│   └── web/               # 零构建原生 JS / CSS 网页工作台
├── client/                # 仅依赖 Python 标准库的本机客户端
│   ├── launcher.py        # 固定入口、冷更新与短命令安装
│   ├── aipm.py            # MCP stdio 桥接、本机文件直传与 CLI
│   └── hook.py            # 可选的 Agent 工具调用过程计数钩子
├── migrations/            # Alembic 数据库迁移链（0001–0021）
├── skills/                # 通用研发示例技能（支持 AIPM_SKILLS_DIR 外置）
├── deploy/                # 环境变量模板、Linux systemd 与 Windows 计划任务脚本
├── scripts/               # 备份恢复、自签 TLS 证书与端到端冒烟脚本
├── docs/                  # 数据模型、MCP 工具、Agent 接入与部署文档
└── tests/                 # 单元测试与数据库集成测试
```

</details>

---

## 测试与验收

```bash
# 运行全部单元测试与数据库集成测试（需 Docker 运行中以创建临时 PostgreSQL）
uv run --frozen python -m unittest discover -s tests -v

# 运行无头 Chromium 浏览器端到端冒烟测试
uv run --frozen --group browser-test playwright install --only-shell chromium
uv run --frozen --group browser-test python -m scripts.smoke_browser

# 验证双会话客户端冷更新
uv run --frozen python -m scripts.smoke_update

# 可选：使用本机 Codex 作为真实宿主验证完整 MCP 端到端链路
uv run --frozen python -m scripts.smoke_codex
```

---

## 文档索引

| 文档 | 内容说明 |
| --- | --- |
| [数据模型与业务规则](docs/data-model.md) | 全部数据库表结构、工作项与版本状态机、管线规则、技能留底与可选 SVN 联动口径 |
| [MCP 工具清单](docs/mcp-tools.md) | 31 个 MCP 工具参数、返回语义、补丁/附件直传约定与负责人决策边界 |
| [本机 Agent 接入指南](docs/host-connections.md) | Claude Code / Codex / Antigravity / Cursor 配置步骤、过程计数钩子与 CLI 指南 |
| [团队服务器部署指南](docs/deployment.md) | Linux systemd / Windows 计划任务、HTTPS 证书、定时备份与升级回滚方案 |
| [界面架构与交互说明](UI-NOTES.md) | 零构建原生前端模块划分、双外观与自定义主题、视图定制与快捷键说明 |

---

## License

本项目基于 [MIT License](LICENSE) 开源，欢迎自由使用、定制与二次开发。
