# 部署到团队服务器

平台默认仅监听本机 `127.0.0.1` 并使用 HTTP。给团队共用时，建议部署在一台常开的服务器上，配合 HTTPS、开机自启与每日自动备份。以下命令以 Linux 为例；Windows 环境将 `.venv/bin/python` 替换为 `.venv\Scripts\python.exe`。

## 环境准备

- **主机**：推荐使用 Linux；Windows 也可运行，但因 Docker Desktop 依赖用户登录会话，服务器账号需保持登录状态。
- **依赖软件**：Docker（Linux 使用 Docker Engine，Windows 使用 Docker Desktop）、Git、[uv](https://docs.astral.sh/uv/)；如需启用 SVN 提交自动关联，再安装 `svn` 命令行工具。
- **网络与端口**：为服务器分配固定内网 IP（建议配内网域名，如 `aipm.example.lan`）。防火墙仅需放行 `18765`（或自定义 `AIPM_PORT`），数据库端口 `15432` 默认仅监听本机无需对外暴露。
- **TLS 证书**：优先使用团队/企业内网证书；若无现成证书，可使用内置的 `scripts.make_cert` 生成私有 CA 与服务器证书。

## 1. 获取代码与安装依赖

```bash
git clone https://github.com/HoodHou/AIPM.git /srv/aipm-hub
cd /srv/aipm-hub
uv sync --frozen
```

## 2. 准备 HTTPS 证书

- **使用已有证书**：将完整证书链和私钥放到 `.local/tls/`，并在第 3 步中指定路径。
- **生成内网自签证书**：传入团队访问平台使用的域名和/或 IP：

```bash
.venv/bin/python -m scripts.make_cert aipm.example.lan 10.0.0.5
```

命令会在 `.local/tls/` 中生成四个文件：

| 文件 | 用途 |
| --- | --- |
| `server.pem`、`server-key.pem` | 平台 HTTPS 证书与私钥 |
| `ca.pem` | 根证书，分发给成员本机信任一次 |
| `ca-key.pem` | 根证书私钥，仅保留在服务器本地，切勿外传 |

服务器证书有效期默认 825 天。到期前或需要追加域名/IP 时，重新执行同一命令并重启平台即可；命令会沿用已有 `ca.pem`，成员无需重新安装根证书。

## 3. 编写配置文件

```bash
cp deploy/env.example .local/env
```

按实际环境修改 `.local/env`：

- `AIPM_PLATFORM_NAME`：可选，自定义平台名称（默认 `AIPM 研发平台`）。
- `AIPM_ITEM_PREFIX`：可选，自定义工作项编号前缀（默认 `TASK`，如设为 `PROJ` 则新工作项编号为 `PROJ-1`）。
- `AIPM_PUBLIC_URL`：对外访问地址，例如 `https://aipm.example.lan:18765`（须与证书 SAN 匹配）。
- `AIPM_BIND=0.0.0.0`：监听所有网卡，允许局域网/内网访问。
- `AIPM_TLS_CERT`、`AIPM_TLS_KEY`：证书与私钥路径。
- `AIPM_SKILLS_DIR`：建议指向仓库外部目录（例如 `/srv/aipm-data/skills`），避免升级拉代码时与网页采纳的技能修改冲突。首次部署可先复制示例技能：`cp -r skills /srv/aipm-data/skills`。
- `AIPM_BACKUP_DIR`：备份目录，建议位于独立磁盘或挂载卷。
- 可选 Git / SVN 只读联动：
  - Git：设置 `AIPM_GIT_REPO`（本地目录或远程 URL）、`AIPM_GIT_DEV`（默认 `main`）及可选 `AIPM_GIT_BASE`（稳定分支），如需认证可配 `AIPM_GIT_TOKEN_FILE` 或 `AIPM_GIT_SSH_KEY`。
  - SVN：设置 `AIPM_SVN_DEV`、`AIPM_SVN_BASE` 等参数。

> 当 `AIPM_BIND` 监听非本机地址时，如果未配置 HTTPS 或未填写 `AIPM_PUBLIC_URL`，平台会主动拒绝启动并给出提示。

## 4. 首次启动与验证

```bash
.venv/bin/python -m hub.local
```

首次启动会自动拉起 PostgreSQL 16 容器、执行 Alembic 数据库迁移并开始监听。在另一个终端执行连通检查：

```bash
curl --cacert .local/tls/ca.pem https://aipm.example.lan:18765/ready
```

返回 `{"database":"ready"}` 即表示就绪。随后在浏览器打开 `AIPM_PUBLIC_URL`，使用 `.local/token` 中的初始管理员令牌登录，在「成员」页添加成员并签发令牌。确认正常后按 `Ctrl+C` 停止，交由下一步的守护进程管理。

## 5. 开机自启与定时备份

### Linux（systemd）

1. 将 `deploy/systemd/` 下的三个单元文件复制到 `/etc/systemd/system/`。
2. 按实际部署用户（须在 `docker` 组内）与目录路径修改 `User`、`WorkingDirectory`、`ExecStart`。
3. 启用服务与每日备份定时器：

```bash
sudo systemctl enable docker
sudo systemctl daemon-reload
sudo systemctl enable --now aipm-hub aipm-hub-backup.timer
```

服务异常退出后 10 秒自动重启，每日 `03:30` 自动执行备份。查看实时日志：`journalctl -u aipm-hub -f`。

### Windows（计划任务）

1. 在 Docker Desktop 设置中勾选「登录时启动」。
2. 预览将要注册的任务：

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows-tasks.ps1
```

3. 确认无误后附加 `-Apply` 注册：
   - `AIPM-HUB`：登录时启动平台，异常停止后 5 分钟内自动拉起。
   - `AIPM-HUB backup`：每日 `03:30` 自动备份。

日志输出位于 `.local\logs\platform.log` 和 `.local\logs\backup.log`。移除任务可使用 `-Remove`。

## 6. 成员接入

若使用自签证书，成员首次接入前先导入管理员提供的 `ca.pem`（导入前建议核对 `make_cert` 输出的 SHA-256 指纹）：

```powershell
# Windows（PowerShell）
Import-Certificate -FilePath ca.pem -CertStoreLocation Cert:\CurrentUser\Root
```

证书信任完成后，成员登录网页并打开「接入 Agent」页，即可直接复制安装提示词或手动命令完成 Agent 接入。

## 7. 备份与恢复

每份备份为一个 `.zip` 归档，包含数据库转储（`database.sql`）与完整技能库（`skills/`），默认**保留近 7 天且最多 7 份**（可通过 `AIPM_BACKUP_KEEP_DAYS` / `AIPM_BACKUP_KEEP` 或命令行参数 `--keep-days` / `--keep` 调整，始终至少保留最新 1 份，并自动清理过期 `.partial` 临时文件）。

手动触发备份：

```bash
.venv/bin/python -m scripts.backup
```

恢复采用「旁路验证、停机切换」流程，不直接覆盖线上数据：

1. 将备份恢复到新数据库与新技能目录：

```bash
.venv/bin/python -m scripts.backup restore /srv/aipm-backups/aipm-backup-20261208-033000.zip --database aipm_restored
```

2. 停止平台服务，将恢复好的库切换为正式库：

```bash
docker exec aipm-hub-local-db-1 psql -U aipm -d postgres -c "ALTER DATABASE aipm RENAME TO aipm_old" -c "ALTER DATABASE aipm_restored RENAME TO aipm"
```

3. 将 `AIPM_SKILLS_DIR` 指向解压出的技能目录并重启平台。
4. 核对数据无误后删除旧库：`docker exec aipm-hub-local-db-1 dropdb -U aipm aipm_old`。

## 8. 升级与回滚

1. 先执行一次完整备份：`.venv/bin/python -m scripts.backup`。
2. 拉取最新代码并同步依赖：`git pull && uv sync --frozen`。
3. 重启服务（启动时会自动执行新增数据库迁移）：
   - Linux：`sudo systemctl restart aipm-hub`
   - Windows：`Stop-ScheduledTask -TaskName AIPM-HUB; Start-ScheduledTask -TaskName AIPM-HUB`
4. 检查 `/ready` 接口与网页访问状态；成员本机客户端会在下次开启会话时自动完成更新。

如升级出现问题，请回退代码版本并按第 7 步从升级前的备份恢复数据库。

## 安全建议

- 监听非本机地址时必须启用 HTTPS；MCP 入口会校验请求 Host，防止跨站访问。
- `.local/token`、`.local/pg-password`、`.local/tls/*-key.pem` 均属敏感密钥，切勿提交到代码仓库或外传。
- 坚持一人一令牌，不要共用个人令牌，确保所有人工与 Agent 行为均可准确审计追溯。
