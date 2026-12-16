# MCP 工具清单

平台通过 `/mcp` 提供 Streamable HTTP 协议入口；支持 stdio 的 Agent 宿主通过本机 `aipm` 客户端转发到同一入口。两种方式均使用个人 Bearer 令牌鉴权，Agent 的权限与令牌所属成员在网页端完全一致。安装与接入方式见 [本机 Agent 接入指南](host-connections.md)。

## 工具总览（共 31 个）

### 执行与交付（11 个）

| 工具 | 主要参数 | 说明 |
| --- | --- | --- |
| `platform_status` | 无 | 返回平台版本、当前令牌对应的成员（编号、姓名、角色）和数据库状态 |
| `find_tasks` | `status`、`mine`、`version`、`query`、`assignee`、`parent`、`tags`、`tag_mode`、`kind`、`flags`、`sort`、`limit` | 检索工作项。无参时默认列出派给自己且待认领的工作项；带搜索词/标签/工种/标记/上级时查全队全状态；只填 `assignee` 查其手头工作（`todo`/`doing`/`checking`/`reviewing`），`-` 表示未指派 |
| `get_task` | `task` | 读取工作项完整详情：目标、输入、交付物、验收标准、检查项、适用技能与技能缺口、依赖、子项、认领信息、补丁、经验与最近动态 |
| `claim_task` | `task`，可选 `agent`、`machine`、`session` | 认领并开始工作，返回完整详情、适用技能包（唯一匹配且未指定技能时自动挂载一次 `auto_pack`）、`core_skills`、`suggested_skills` 及同步骤经验 |
| `update_task` | `task`，可选 `note`、`blocker`、`revisions`、`release`、`lessons`、`diff_path`（或 `diff`） | 上报进度或阻塞、补登 SVN 修订号、记录经验、附带补丁或释放认领（管理者可释放他人） |
| `list_tags` | 无 | 列出平台标签库（名称、颜色、分组及使用次数） |
| `submit_task` | `task`、`summary`，可选 `changes`、`revisions`、`lessons`、`skill_changes`、`diff_path`（或 `diff`） | 交付工作项进入待审核。建议 `summary` 包含「验收证据」「人工验收方式」两栏（缺失时会通过 `missing_sections` 提示）；可一并提交经验与技能改动提案 |
| `propose_skill` | `changes` | 不绑定工作项，直接向技能库提交新技能或改动提案（支持带图片），待管理者在网页端审批 |
| `find_skills` | `query`、`tag`、`fits` | 检索技能库与技能包，返回名称、触发说明、档位/领域及附件列表 |
| `load_skill` | `skill`，可选 `file`、`task`、`version` | 读取技能正文或附件并记录读取指纹；传入历史指纹 `version` 可查看留底旧版（不可同时传 `task`） |
| `hand_over_task` | `task`、`to`、`note`，可选 `lessons`、`diff_path`（或 `diff`） | 直接将工作项转交给另一位在职成员，附交接说明与未提交改动补丁，回到待认领等待接手 |

### 规划与协作（8 个）

| 工具 | 主要参数 | 说明 |
| --- | --- | --- |
| `create_task` | `title`，可选 `version`、`parent`、`assignee`、`starts_on`、`kind`、`goal`、`inputs`、`deliverables`、`acceptance`、`skills`、`checks`、`tags`、`depends_on`、`reviewers`、`draft`、`pipeline`、`pipeline_assignees` | 新建工作项；传入 `pipeline` 可直接按步骤生成子项；执行者派给他人时自动成为草案 |
| `edit_task` | `task` 及待修改字段 | 修改工作项属性；版本、上级、执行者、开始日期传 `-` 表示清空，文本字段传空字符串表示清空 |
| `comment_task` | `task`、`body` | 在工作项下发表留言 |
| `propose_breakdown` | `task`、`items`，可选 `note` | 将工作项拆解为 1–30 个子项草案，支持建议执行者、开始日期与先后依赖 |
| `change_task_state` | `task`、`state`、`reason` | 搁置、放弃或重新打开工作项（仅管理者） |
| `get_overview` | 无 | 获取当前待办概览：我的工作、进行中、待审核、待确认草案、未指派、到达开始日期未开工项（`start_due`）、活跃版本与近期动态 |
| `find_members` | 无 | 列出团队成员及每人各状态工作项计数 |
| `find_activity` | 可选 `task`、`version`、`member`、`limit` | 按工作项、版本或操作者查询动态事件流 |

### 附件传达（3 个）

| 工具 | 主要参数 | 说明 |
| --- | --- | --- |
| `upload_attachment` | `task`，`path` 或 `filename`+`content`，可选 `note`、`kind`、`encoding` | 上传 `.diff`、`.md`、日志、图片、视频或二进制附件（工作项归档后保留 7 天自动清理） |
| `list_attachments` | `task` | 列出工作项下的所有附件、类型、大小与过期时间 |
| `read_attachment` | `attachment_id`，可选 `start_line`、`end_line` | 按行分页读取文本附件或小体积 Base64 内容 |

### 版本、提交与管线（9 个）

| 工具 | 主要参数 | 说明 |
| --- | --- | --- |
| `get_version` | 可选 `version`、`released` | 查询单个版本详情或列出活跃版本；`released=true` 同时包含已暂停/已发布/已复盘版本 |
| `get_merge_list` | `version` | 查看版本已勾选工作项的 Git/SVN 提交、合并指令 `command`（`git cherry-pick ...` 或 `合并r...`）、合并前检查 `findings` 与分支核验状态 |
| `find_commits` | 可选 `state`、`author`、`query`、`limit` | 查看开发分支 Git/SVN 提交及工作项关联状态（`unlinked`/`linked`/`ignored`/`all`） |
| `create_version` | `label`、`kind`，可选 `batch`、`starts_on`、`freezes_at`、`planned_on`、`scheduled`、`notes` | 新建版本（`release` / `hotfix` / `test` / `unversioned`，仅管理者） |
| `edit_version` | `version` 及待修改字段，可选 `stage`、`reason` | 编辑版本信息或推进/暂停/恢复阶段（仅管理者；发布不在此处） |
| `get_pipeline` | 可选 `pipeline`、`archived`、`revision` | 列出管线或查看管线步骤、在途进度与历史版本留底 |
| `get_pipeline_health` | `pipeline`，可选 `days`、`revision` | 查看各步骤等待/执行/审核中位时长、退回/阻塞次数、技能读取情况与经验统计 |
| `save_pipeline` | `name`、`steps`，可选 `pipeline`、`kind`、`description`、`active`、`is_default`、`note`、`restore` | 新建、修改、归档/恢复或按历史版本还原管线（仅管理者） |
| `apply_pipeline` | `task`、`pipeline`，可选 `assignees` | 为草案或待认领工作项套用管线，生成带先后依赖的步骤子项 |

## 关键调用约定

### 补丁与附件直传（不经过模型上下文）

- **`.diff` 补丁**：建议先生成文件（如 `git diff --output=task-12.diff` 或 `svn diff > task-12.diff`），在 `submit_task` / `update_task` / `hand_over_task` 中填写本机绝对路径 `diff_path`。本机接入程序 `aipm` 会直接读取文件并自动处理 UTF-8/BOM/UTF-16/GBK 编码与 LF 统一（上限 200 KB），避免模型抄写损坏补丁。直连 `/mcp` 时请填写 `diff` 或直接 `POST /api/v1/items/{id}/diff`。
- **磁盘附件与技能图片**：在 `upload_attachment`、技能改动提案中优先传本机绝对路径 `path`，由 `aipm` 客户端直接上传（附件单文件上限 20 MB，技能图片单张上限 1 MB，PNG/JPEG/GIF/WebP 入库前会做完整性校验）。客户端拒绝读取 `~/.aipm-hub` 令牌目录内的文件。

### 技能改动合并规则

- 修改已有技能的 `SKILL.md` 时，提议中省略的单行元数据字段（`tags`、`scope`、`domain`、`owner`、`for`、`paths`、`includes`、`separate` 等）会在入库时保留现有值；如需显式清空某字段，将其写成空值（如 `owner:`）。
- 提议内容包含疑似私钥或 API Token 等密钥特征时会被服务端拒绝。

### 只读与写入标注

- **只读工具（16 个）**：`platform_status`、`find_tasks`、`list_tags`、`get_task`、`find_skills`、`load_skill`、`list_attachments`、`read_attachment`、`get_version`、`get_merge_list`、`find_commits`、`get_overview`、`find_members`、`find_activity`、`get_pipeline`、`get_pipeline_health`。
- **写入工具（15 个）**：其余工具均标注为非破坏性平台写入（不删除历史记录），各宿主可据此管理用户确认策略。

### 留给负责人的决策

确认草案、审核通过/退回、勾选发布清单、标记发布、管理成员与令牌、采纳/不采纳经验、采纳/不采纳技能改动、退回技能旧版、忽略/恢复提交、移除误登记的修订号仅限网页端由负责人操作，不暴露 MCP 写入工具。
