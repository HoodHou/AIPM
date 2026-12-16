# AIPM Hub · 界面架构与交互说明

前端位于 `hub/web/`，采用零构建依赖的原生 ES Module 与原生 CSS 变量实现，所有数据均通过 `/api/v1/*` JSON 接口交互，文本内容全程以 DOM API 构建、不拼接原始 HTML。

## 页面与核心视图

- **工作台（Dashboard）**：左侧为待办与管理队列（支持阻塞筛选、到达开始日期提醒），右侧为 Agent 执行席与实时负荷，下方展示版本排期与近期动态。静默刷新时保留滚动位置、焦点与筛选状态。
- **版本（Versions）**：支持卡片、阶段看板、路线图与表格四种视角；详情页提供阶段轨道、版本状态切换（阻塞/搁置/取消及原因）、工作项流程视图、发布清单勾选与可选 SVN 合并预检。
- **工作项（Items）**：支持表格、看板、按执行者/版本分组与时间线视角，融合了主子任务树形折叠、可定制显示列、标签筛选、URL 状态同步、成员级「常用视图」、Shift 批量多选与批量编辑/批量审核。
- **工作项详情抽屉（Drawer）**：并排展示验收标准、本次交付（Markdown / 原文切换）、`.diff` 专业补丁视图、图片画廊/灯箱缩放、视频分段播放与父子家族导航；支持关联任务跳转返回栈（`Alt+←`）、清单逐项翻看（`J`/`K`）以及一键复制链接。
- **审核问题看板（Issues）**：汇总审阅中发现但不退回原单的问题子项，支持按状态追踪与快速提单附截图。
- **管线（Pipelines）**：支持并行步骤流程预览、管线版本历史与恢复、按步骤维度的耗时与退回体检以及经验采纳管理。
- **技能库（Skills）**：支持按档位/领域/状态分组、Skill Pack 视图、在线编辑与配图、内容指纹历史版本回溯以及改动提案差异审批。
- **成员与接入（Members / Connect）**：成员页展示角色、个人令牌签发/吊销与 Agent 在线连接状态及客户端版本；接入页按当前平台地址与 `AIPM_PLATFORM_NAME` / `AIPM_ITEM_PREFIX` 动态生成一键 Agent 安装提示词、手动配置命令与 CLI 示例。

## 全局交互与外观系统

- **命令面板（`Ctrl+K` / `⌘K`）**：全局检索工作项、版本、管线、技能与页面，提供快捷新建、深浅色切换与外观切换。
- **双外观与自定义主题**：支持「新版（`next`）」与「经典（`classic`）」两套外观，支持深浅色切换、六款主色预设或自定义取色器/HEX、背景着色深浅、密度、桌面导航与动效设置。外观偏好跟随当前成员账号保存（只读账号保存在本机浏览器）。
- **品牌动态加载**：前端启动时读取 `/health` 中的 `name` 与 `item_prefix`，自动同步浏览器标题、侧栏品牌名称与编号占位提示。

## 模块划分

| 文件 | 职责 |
| --- | --- |
| `hub/web/index.html` | 入口页面、默认标题、SVG 图标与样式加载顺序 |
| `hub/web/app.js`、`hub/web/shell.css`、`hub/web/icons.js` | 路由、登录、侧栏与移动端导航、工作项抽屉、快捷键与 SVG 图标 |
| `hub/web/api.js`、`hub/web/ui.js` | HTTP 封装、401 鉴权回调、通用弹窗表单、复制与轻提示 |
| `hub/web/appearance.js` | 外观设置弹窗、即时预览、主色/着色计算与账号级持久化 |
| `hub/web/command.js`、`hub/web/command.css` | 顶栏工具与 `Ctrl+K` 全局命令面板 |
| `hub/web/views.js` | 各主页面装组装、技能库详情/审批、成员页与接入页 |
| `hub/web/worklist.js`、`hub/web/workviews.css`、`hub/web/saved-views.js` | 工作项树形折叠/分组/列定制表格、批量操作与成员常用视图 |
| `hub/web/desk.js`、`hub/web/desk.css`、`hub/web/relay.js`、`hub/web/relay.css` | 工作台待办队列、排期负荷与 Agent 执行席 |
| `hub/web/flow.js`、`hub/web/family.js`、`hub/web/family.css` | 管线编辑器、流程预览、路线图与父子任务家族导航 |
| `hub/web/item.js`、`hub/web/md.js`、`hub/web/diff.js` | 工作项详情、富媒体附件画廊/灯箱、安全 Markdown 渲染与 `.diff` 视图 |
| `hub/web/issues.js`、`hub/web/issues.css` | 审核问题看板与带截图快速提问题弹窗 |
| `hub/web/parts.js`、`hub/web/app.css`、`hub/web/signals.css`、`hub/web/next.css` | 通用组件、表单弹窗、状态信号徽章以及经典/新版两套视觉体系 |
