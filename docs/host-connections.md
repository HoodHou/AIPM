# 本机 Agent 接入指南

登录平台网页后打开「接入 Agent」页，系统会按当前平台地址自动生成一键安装提示词与手动配置命令。本文档说明各步骤原理、客户端命令行用法以及宿主适配要点。

## 1. 准备个人令牌

在网页「成员」页点击自己所在行的「我的令牌」签发令牌，并保存到本机用户目录（默认 `~/.aipm-hub/token`；Windows 为 `%USERPROFILE%\.aipm-hub\token`）。令牌仅在签发时展示一次，数据库只保留摘要；切勿将令牌明文提交进项目代码库。

本机开发调试时，也可以直接将 `AIPM_TOKEN_FILE` 指向仓库 `.local/token`。

## 2. 安装固定入口

每台机器只需安装一次，客户端仅依赖 Python 标准库（Python 3.10+）：

### Windows（PowerShell）

```powershell
$env:AIPM_URL = "http://127.0.0.1:18765"
Invoke-WebRequest "$env:AIPM_URL/client/launcher.py" -OutFile "$env:TEMP\aipm-launcher.py"
python "$env:TEMP\aipm-launcher.py" install
```

### macOS / Linux

```bash
AIPM_URL="http://127.0.0.1:18765" python3 -c "import urllib.request,tempfile,subprocess,sys; p=tempfile.NamedTemporaryFile(suffix='.py',delete=False).name; urllib.request.urlretrieve('http://127.0.0.1:18765/client/launcher.py',p); sys.exit(subprocess.call([sys.executable,p,'install']))"
```

安装完成后会在 `~/.aipm-hub/`（可通过 `AIPM_HOME` 自定义）生成：

- `launcher.py`：固定启动入口，每次启动 MCP 或 CLI 时向 `/client/manifest.json` 检查更新，核对来源、大小、SHA-256 与语法后原子缓存安装。
- `hook.py`：可选的本地工具过程计数钩子。
- `aipm` / `aipm.cmd`：命令行短入口，并记录当前接入的平台地址 `url`。

若团队服务器使用自签 HTTPS 证书，请将管理员提供的 `ca.pem` 放入 `~/.aipm-hub/ca.pem`（或配置 `SSL_CERT_FILE`）。

## 3. 注册到 Agent 宿主

### Claude Code

```powershell
claude mcp add --scope user aipm --env AIPM_URL=http://127.0.0.1:18765 --env AIPM_TOKEN_FILE="$env:USERPROFILE\.aipm-hub\token" -- python "$env:USERPROFILE\.aipm-hub\launcher.py" mcp
claude mcp list
```

`--scope user` 为全局生效；若只对当前仓库生效，改为 `--scope project`（或 `--scope local`）。

### Codex

```powershell
codex mcp add aipm --env AIPM_URL=http://127.0.0.1:18765 --env AIPM_TOKEN_FILE="$env:USERPROFILE\.aipm-hub\token" -- python "$env:USERPROFILE\.aipm-hub\launcher.py" mcp
```

配置将写入 `~/.codex/config.toml` 的 `[mcp_servers.aipm]`；如需项目级隔离，可写入项目目录的 `.codex/config.toml`。

### Antigravity / Cursor

将以下配置增量合并进宿主对应的 `mcp_config.json` / `mcp.json`（保留已有的其他 `mcpServers` 项，路径替换为本机绝对路径）：

```json
{
  "mcpServers": {
    "aipm": {
      "command": "python",
      "args": ["C:/Users/<你的用户名>/.aipm-hub/launcher.py", "mcp"],
      "env": {
        "AIPM_URL": "http://127.0.0.1:18765",
        "AIPM_HOME": "C:/Users/<你的用户名>/.aipm-hub",
        "AIPM_TOKEN_FILE": "C:/Users/<你的用户名>/.aipm-hub/token"
      }
    }
  }
}
```

#### Antigravity 常驻规则（推荐）

部分宿主不会自动将 MCP Server 下发的 `instructions` 注入首轮系统上下文，而是保存到本地目录 `~/.gemini/antigravity/mcp/aipm/instructions.md`。建议在 `~/.gemini/GEMINI.md`（Windows 为 `%USERPROFILE%\.gemini\GEMINI.md`）中追加一段简短常驻规则，引导 Agent 动手改代码前先阅读平台流程说明（接入页已内置可一键复制的规则文本，并与 `AIPM_PLATFORM_NAME` 保持同步）。

## 4. 验证连通

新开一个 Agent 会话并执行：

> 用 `aipm` 的 `platform_status` 确认当前身份，再用 `find_tasks` 查看派给我的待认领工作项。

成功认领后，在网页工作台「进行中」与「成员」页即可看到当前成员、Agent 名称与机器名。

## 5. 过程计数钩子（可选）

如果希望在交付记录下方展示本次任务的工具调用次数、出错与重试次数及改动文件列表，可为 Agent 安装本地钩子（不安装不影响正常使用）：

```powershell
python "$env:USERPROFILE\.aipm-hub\launcher.py" hook-config --host claude-code
python "$env:USERPROFILE\.aipm-hub\launcher.py" hook-config --host codex
python "$env:USERPROFILE\.aipm-hub\launcher.py" hook-config --host antigravity
```

命令仅打印对应宿主的 JSON 配置片段，请增量合并到对应配置文件中：

| 宿主 | 配置文件位置 |
| --- | --- |
| Claude Code | 当前项目 `.claude/settings.local.json` 或全局 `~/.claude/settings.json` |
| Codex | 当前项目 `.codex/hooks.json` 或全局 `~/.codex/hooks.json`（新增后在会话 `/hooks` 中确认信任） |
| Antigravity | 当前工作区 `.agents/hooks.json` 或全局 `~/.gemini/config/hooks.json` |

钩子仅向 `~/.aipm-hub/activity/<日期>.jsonl` 记录时间、Agent、会话 ID、工作目录、工具名、是否成功和改动文件路径，不记录对话正文或文件内容，不主动联网，14 天自动过期删除。在交付成功时由客户端汇总当前工作目录在认领至交付期间的统计数据上报给平台。

## 6. 命令行模式（CLI）

客户端内置与 MCP 等价的命令行接口，适用于终端脚本、批处理与 CI 自动化（权限校验与审计留痕完全一致）：

```bash
# macOS / Linux
~/.aipm-hub/aipm tools
~/.aipm-hub/aipm tools get_task
~/.aipm-hub/aipm call get_task task=TASK-12 --pick "status,title"
~/.aipm-hub/aipm call submit_task --file deliver.json
```

```powershell
# Windows PowerShell（建议直接用 python 调用 launcher.py，避免 cmd.exe 特殊字符转义）
python "$env:USERPROFILE\.aipm-hub\launcher.py" tools
python "$env:USERPROFILE\.aipm-hub\launcher.py" call get_task task=TASK-12 --pick "status,title"
python "$env:USERPROFILE\.aipm-hub\launcher.py" call submit_task --file deliver.json
```

常用参数与注意事项：

- **传参方式**：支持 `键=值`、`--json '{...}'` 与 `--file path.json`（`-` 表示标准输入）混用，同名字段以 `键=值` 优先。
- **PowerShell 注意事项**：带逗号的值需加引号（如 `--pick "status,title"`）；Windows PowerShell 5.1 会剥离 `--json` 参数内双引号，长文本或 JSON 参数建议一律通过 `--file` 传入 UTF-8 文件。
- **本地文件路径**：`upload_attachment` 的 `path`、`submit_task`/`update_task`/`hand_over_task` 的 `diff_path`、技能改动的 `path` 均支持在 CLI 中使用相对路径（MCP 会话中须使用绝对路径）。
- **字段提取与图片导出**：`--pick a,b.c` 按点路径提取字段；返回包含图片时可用 `--save-images <目录>` 保存到本地。
- **调用身份标识**：默认记录为 `cli`，加 `--as <名称>` 记为 `cli/<名称>` 便于区分脚本来源。
- **退出码**：`0` 成功；`1` 平台拒绝或网络失败；`2` 本地参数或用法错误（未触发远端调用）。

## 宿主支持与传输安全

| 宿主 / 接入方式 | MCP 接入 | 本机文件/补丁直传 | 过程计数钩子 | 备注 |
| --- | --- | --- | --- | --- |
| Claude Code | 支持（stdio） | 支持 | 支持 | 自动接收服务端 `instructions` |
| Codex | 支持（stdio） | 支持 | 支持 | 新增钩子需在 `/hooks` 确认 |
| Antigravity | 支持（stdio） | 支持 | 支持 | 建议在 `GEMINI.md` 增加常驻规则 |
| Cursor | 支持（stdio） | 支持 | — | 写入 `.cursor/mcp.json` 或全局配置 |
| Streamable HTTP 直连 | 支持（`/mcp`） | 经 REST 上传 | — | 需携带 `Authorization: Bearer <令牌>` |

客户端仅允许连接 **HTTPS** 地址或本机回环 HTTP 地址（`127.0.0.1` / `localhost` / `::1`），防止个人令牌在网络中明文传输。团队跨机访问请参考 [团队服务器部署指南](deployment.md)。
