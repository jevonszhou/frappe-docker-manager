# Frappe Docker Manager · v2.0.0

FDM 在 Linux 主机上通过 Docker Compose 管理 Frappe、ERPNext、第三方 APP 和多站点。本文说明当前版本的操作。参阅 [版本记录](CHANGELOG.md) 和 [生产验收手册](docs/OPERATIONS.md)。

## 安装客户端

准备 Linux x86_64、Python 3.11–3.13、Git、Docker Engine 和 Compose v2。用同一部署账户执行命令，确认 Docker 上下文、磁盘余量和网络。下载 [Release](https://github.com/jevonszhou/frappe-docker-manager/releases/tag/v2.0.0) 的两个同名附件到同一目录，校验通过后安装。

```sh
sha256sum -c frappe-docker-manager-v2.0.0.zip.sha256 &&
unzip frappe-docker-manager-v2.0.0.zip &&
cd frappe-docker-manager-v2.0.0 &&
sh install.sh
export PATH="$HOME/.local/bin:$PATH"
fdm --version
fdm --help
```

把 PATH 设置写入用户的 shell 配置以长期生效。已有客户端会备份到同目录的 fdm.bak.*，安装只替换工具。也可以从 [GitHub Packages](https://github.com/users/jevonszhou/packages/container/package/frappe-docker-manager) 提取客户端。固定版本标签为 2.0.0，latest 跟随正式发布。此镜像用于分发 CLI，ERPNext 和 Docker 运行环境另行准备。

```sh
(
  set -eu
  image=ghcr.io/jevonszhou/frappe-docker-manager:2.0.0
  docker pull "$image"
  docker run --rm "$image" --version
  tmp=$(mktemp -d)
  id=$(docker create "$image")
  trap 'docker rm "$id" >/dev/null' EXIT
  docker cp "$id:/usr/local/bin/fdm" "$tmp/fdm"
  mkdir -p "$HOME/.local/bin"
  install -b -m 755 "$tmp/fdm" "$HOME/.local/bin/fdm"
  rm "$tmp/fdm"
  rmdir "$tmp"
)
```

## 部署与日常检查

全局参数放在子命令之前。默认目录为 `~/gitops/frappe`，可用 FDM_ROOT 或 `--root /绝对路径` 选择。不同部署应使用独立目录、项目名及端口。保护 state.json、frappe.env、备份与密钥，勿提交至 Git。只允许可信账户访问 Docker。

```sh
docker compose version
fdm install --mode persistent
fdm status
fdm version
fdm available
fdm list
fdm doctor
fdm backup
fdm readiness --max-age-hours 24
```

首次安装按提示输入站点（如 frappe.local）、项目名、端口、数据库账号与密码、管理员密码、分支、APP 和镜像精确标签。按所选模式显示相应选项。将域名解析至主机，访问 http://frappe.local:端口，使用 Administrator 登录。公网通过受限 Host 的 HTTPS 代理访问，并转发 WebSocket。

| 模式 | 用法 |
| --- | --- |
| persistent | 持久化 Bench，支持动态安装 APP、资源构建及同主版本核心升级 |
| official | 默认模式，使用官方 ERPNext 镜像，按镜像内已有 APP 安装 |
| custom | 构建包含所选 APP 的镜像，需要构建环境与额外空间 |

- 已有部署先运行 `fdm config migrate --dry-run`，备份配置后用 `fdm config migrate`。写操作也会检查配置版本。未知格式需人工核查。
- 服务管理使用 `fdm start`、`fdm stop`、`fdm restart`。维护后检查网页、登录、队列、附件、调度与报表。readiness 逐站检查服务、路由、数据库、运行标志和普通备份，异常返回非零。
- 锁等待默认 30 秒，单条部署命令默认 3600 秒。示例 `fdm --lock-timeout 120 --command-timeout 7200 --debug status`。可用 FDM_COMMAND_TIMEOUT 设置超时。交互时仍持锁，勿删除 .lock。
- `fdm check-update` 检查 GitHub 正式标签，`fdm self-update` 更新客户端，`--yes` 跳过确认。独立缓存位于 ~/.local/share/fdm/source。需要固定正式版时使用发布附件。

## APP 与版本管理

```sh
fdm app registry list
fdm app search education
fdm app registry add my_app https://github.com/OWNER/my_app
fdm app releases crm
fdm app branches hrms
fdm app install crm --latest
fdm app install https://github.com/OWNER/my_app@main
fdm app update crm --ref v16.10.0 --dry-run
fdm app update crm --ref v16.10.0 --dirty abort --assets auto
fdm app update --all --dry-run
fdm app uninstall my_app
fdm app registry remove my_app
```

将示例仓库、版本和名称换为已审查的目标。仅信任确认过的代码。搜索限 GitHub 公开同名仓库。持久化单站可递归检查依赖并选择兼容正式标签，动态依赖和业务兼容性仍需自行验收。指定单一版本可用 --ref、--tag 或 --branch，勿与 --latest 混用。--all 更新有源码的适用 APP，执行前检查预览。

本地修改处理可选 ask、abort、stash、backup。保存后人工核查差异再决定是否合并。更新时 --assets auto 自动判断，app 强制按 APP 构建。卸载可能清除业务数据，先做好完整备份。另有 app remove、app-install 和 app-uninstall 入口，参数以各自 --help 为准。

## 备份、异地复制与恢复

```sh
fdm backup run
fdm backup list --verify
fdm backup show latest
fdm backup verify --all
fdm backup verify latest --deep
fdm backup health --max-age-hours 24
fdm verify-backup /path/to/batch
fdm restore latest --dry-run
```

裸 `fdm backup` 创建普通完整备份。核对数据库、公开和私有附件、站点配置及 manifest.json。verify-backup 可脱离部署检查批次目录。verify 检查完整性，V3 还检查附件角色与目录。--deep 在运行中的目标站点执行恢复预检，health 要求最新普通 V3 备份在时限内且通过预检。检查点不计入健康时限。预检无法证明实际还原成功，定期在隔离环境验证数据库、加密字段和附件。

```sh
fdm backup init-target /mnt/remote/fdm
fdm backup copy latest --offsite /mnt/remote/fdm
fdm backup list --from-dir /mnt/remote/fdm
fdm backup verify latest --deep --from-dir /mnt/remote/fdm
fdm backup health --from-dir /mnt/remote/fdm
fdm backup schedule --at 02:30 --keep 7 --days 14 --offsite /mnt/remote/fdm
fdm backup status
fdm backup prune --keep 7 --days 14 --offsite /mnt/remote/fdm
```

先挂载独立存储并准备专用目录。FDM 使用本机文件系统路径，传输、加密、挂载和远端保留由管理员配置。定时任务使用本地时间和 systemd 用户计时器，检查退出登录后用户服务能否运行。取消用 `fdm backup unschedule`。

prune 默认预览，确认后追加 --apply。保留最新 N 份和最近 N 天的并集，仅清理本地普通 V3 批次。指定 --offsite 时须有匹配的副本。最新普通备份预检失败会阻止清理。run 或 schedule 带 --keep 时会实际清理，复制失败请先重试 copy。

恢复前冻结写入、另存当前数据并核对目标站点。用明确的批次 ID 替换下方 ID，检查预览后再执行第二条并按提示确认。恢复会覆盖数据库和附件。可用本地批次目录，使用本地 ID 时省略 --from-dir。

```sh
fdm restore ID --from-dir /mnt/remote/fdm --dry-run
fdm restore ID --from-dir /mnt/remote/fdm
```

## 升级与回滚

```sh
fdm core status
docker pull frappe/erpnext:v16.64.1
fdm core upgrade --tag v16.64.1 --dry-run
fdm core upgrade --tag v16.64.1
fdm history --operations
fdm core rollback ID --dry-run
fdm app rollback ID --dry-run
```

示例针对持久化单站从 v16.64.0 升级到 v16.64.1。预检需要本地目标镜像。镜像模式使用 `fdm update --tag TAG`，单独迁移数据库用 `fdm migrate`。升级前验证异地副本，记录镜像与 APP 版本。使用对应最近一次可回滚的升级或 APP 更新编号，核对预览后移除 --dry-run。若已开始数据库迁移，须按提示加 --restore-backup，将覆盖升级后的新增数据。不要仅切换代码版本。

## 多站点、克隆与跨服务器迁移

```sh
fdm site list
fdm site create team.test --dry-run
fdm site create team.test
fdm site use team.test
fdm --site team.test list
fdm --site team.test app install erpnext
fdm --site team.test backup
fdm --site team.test restore latest --dry-run
fdm --site team.test migrate
fdm site domains show
fdm site domains enable
```

use 保存当前选择，--site 仅覆盖本次支持的操作。逐站设置备份和定时任务。共享 Bench 的站点需要独立数据库及账号，只允许按站安装或卸载已部署 APP，如 `fdm --site team.test app uninstall erpnext`。共享代码、镜像及核心升级需要独立维护方案。domains enable 重建 frontend 并按 Host 路由，先配置 DNS、代理允许列表与 TLS。domains disable 恢复主站路由。

```sh
fdm --site team.test site clone lab.test
fdm --site team.test site export /secure/team.zip
# 加密传送到已准备相同 APP 与版本的目标服务器后执行
fdm site import /secure/team.zip replica.test --dry-run
fdm site import /secure/team.zip replica.test
fdm site activate replica.test
```

导出文件路径必须尚不存在。迁移包含敏感数据和密钥。切换前停止源站写入，核验数据、附件、外部接口和密钥。克隆或导入后保持隔离。activate 默认只解除维护，确认不会重复执行任务或发信后才按需追加 --resume-scheduler 和 --enable-email。删除前切换到其他站点，先用 `fdm site delete lab.test --dry-run`，核实备份后去掉 --dry-run。主站、当前站和最后一个站点受保护。

## 中断与故障恢复

```sh
fdm doctor --lock-only
fdm doctor
fdm history --limit 20
fdm history --operations --status failed
fdm history --app crm
fdm history --show ID
fdm recover --dry-run
fdm --site team.test recover --dry-run
```

1. 保留现场。检查容器日志、数据库、APP、任务进程和检查点。超时后容器内命令可能仍在运行。确认中断任务已终止并核查影响后，才用 `fdm acknowledge ID` 处理 pending.json。此操作不会解除数据恢复保护。
2. 安装或更新符合安全条件时用 `fdm recover` 尝试恢复服务。恢复或迁移失败后避免直接启动。按预检提示使用对应回滚或人工修复，勿删除数据卷、operation.json 或 site-recovery 记录。
3. 人工核实修复结果后用 `fdm recover --resolve ID`，站点独立操作用 `fdm --site team.test recover --resolve ID`。按提示输入完整确认语。站点核销保留维护、调度和邮件标志。其他站点可显式指定站点执行允许的独立操作。重新执行 doctor、备份健康检查和 readiness。

兼容入口 `FDM_ROOT=/绝对部署目录 sh manage-runtime.sh backup` 需要已初始化的 state.json。仅有 .env 的独立部署须先保全原环境并在隔离环境迁移。禁止通过兼容入口直接恢复裸 SQL。

## 运维平台与自动化

所有命令均在 Linux 部署主机执行。先通过 `fdm --root /srv/fdm/prod ops report` 核对实例。以下命令使用当前 FDM_ROOT。ops 的报告、矩阵、预检与任务结果以 JSON 输出，代理配置、Web 服务及令牌路径除外。检查退出码后再解析结果。默认以 stable 选择正式版标签，`fdm check-update --channel main` 或 `fdm self-update --channel main` 可明确选择开发分支。

### 实例与声明式部署

```sh
export FDM_ROOT="$HOME/gitops/frappe"
fdm ops deploy deploy.json
fdm ops deploy deploy.json --apply
fdm ops register prod
fdm ops instances
fdm ops report
fdm ops matrix
fdm ops proxy frappe.local > /tmp/frappe.nginx.conf
```

deploy.json 示例（首次部署使用空目录，勿在已有生产站点执行安装）：

```json
{"project":"frappe","site":"frappe.local","port":8000,"tag":"v16.64.0","apps":["erpnext"],"db_file":"db.secret","admin_file":"admin.secret"}
```

密码文件相对配置文件定位，当前用户拥有、权限 0600，分别提供至少 12 字符的不同密码。自动安装支持 persistent 和官方 v16 镜像内应用，apps 可为空数组。未完成的声明式安装须核实站点、容器及数据库状态，确认安全后用 `fdm ops deploy deploy.json --repair --apply` 续装。禁止盲目重复建站。状态和部署环境文件包含数据库密码，需限制主机权限。主机 Docker 命令经标准输入传送建站和恢复参数，容器管理员仍可读取容器内进程参数。

每个实例在自己的 --root 下 register，须使用独立项目、目录和端口。实例索引保存在 ~/.local/share/fdm/fleet。用 `fdm ops unregister prod` 移除登记，部署数据保留。proxy 输出宝塔证书目录布局的 Nginx 配置。核对域名、证书、上传限制、代理链和已有站点，执行 nginx -t 通过后由管理员部署。证书申请与续期由外部工具负责。

### 升级与故障处理

```sh
fdm ops stage-app crm v16.10.0
fdm ops upgrade v16.64.1
fdm ops resume ID
```

默认仅预览。先检查磁盘空间，建立独立冷备，停止外部写入，再对选定命令追加 --apply。

- stage-app 仅适用于单站持久化部署中已有的干净 Git APP，要求更高的正式标签和已安装依赖。新卷内重建依赖与资源，保留旧 Bench、sites 和配套数据库检查点。使用 core rollback ID --dry-run 检查精确回退，已迁移时必须指定 --restore-backup。
- upgrade 专用于共享 Bench，复用核心镜像预检。请先拉取目标镜像。维护期间检查队列、停止前端与工作进程、建立逐站检查点并切换共享卷。任一站点失败时检查 history --show ID，排除故障并核对未完成迁移可安全重试后，用 resume ID --apply 续跑。仅支持切换完成后向前续跑。切换前失败或数据损坏需人工核查或从冷备新建实例。请勿将单站回滚用于共享升级。
- 每个站点的维护与调度状态单独记录。后台任务排空检查最长约 120 秒，队列过大或超时需人工检查。操作日志达到 8 MiB 后轮换，保留 4 份。用 `fdm ops cleanup --days 30` 预览旧轮转日志，再加 --apply 清理。不会删除数据库、历史卷或检查点。

### 整机冷备与隔离恢复

安装 restic，单独准备加密仓库和仓库密码文件（0600）。可使用独立挂载、SFTP 或 restic 支持的对象存储。只使用可信仓库，离线保管密钥。首次使用空仓库执行一次 restic init。

```sh
export RESTIC_REPOSITORY=sftp:backup@nas:/backup/fdm
export RESTIC_PASSWORD_FILE="$HOME/.config/fdm/restic.key"
fdm ops snapshot
fdm ops snapshot --apply
fdm ops retain
fdm ops drill SNAPSHOT_ID /srv/fdm-drill
fdm ops clone SNAPSHOT_ID /srv/fdm-lab --project fdmlab --port 18082 --apply
fdm --root /srv/fdm-lab start
fdm --root /srv/fdm-lab ops report
```

冷备要求持久化标准命名卷，实际执行会短暂停服。先预留全部卷的明文暂存空间，限制访问，使用加密磁盘。快照覆盖 Compose 命名卷、部署配置和镜像标识，主机系统、证书、Docker 镜像本身和外部数据库另行备份。retain 按项目标签与主机分组，保留最近 2 份及日 7、周 4、月 12 份。--apply 全量读取校验后执行 forget，空间回收另行安排。

drill 解密并核验清单和文件，目标必须不存在。clone 需要新项目名、端口和目录，目标主机须备齐相同镜像并能拉取上游提交。恢复后默认停机，启动后网络限内部、端口限本机、调度及队列禁用。核对数据库、附件、加密字段、业务报表与访问隔离。跨服务器切换需独立验收后再配置生产网络、队列、调度与 DNS，禁止直接暴露测试副本。

### 监控与通知

```sh
fdm ops soak --interval 300 --count 288
fdm ops monitor alerts.json --interval 300 --count 0
```

soak 周期性运行 readiness 并输出累计失败数。count 为 0 时持续运行。建议由受限 systemd 服务托管。monitor 在失败与恢复时发送状态通知，使用当前用户的 0600 配置，按需保留下列渠道。避免把真实凭据提交到 Git。

```json
{"wecom":"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=REPLACE","webhook":"https://example.org/fdm","smtp":{"host":"smtp.example.org","port":465,"user":"user","password":"REPLACE","from":"fdm@example.org","to":"ops@example.org"}}
```

### Web 控制台与 API

```sh
fdm ops tokens
fdm ops web "$FDM_ROOT/console-users.json" --port 8787
```

tokens 仅新建一次配置，每个账号有 role 和独立 token。按人员分配账号、删除闲置账号，变更令牌及实例登记后重启控制台。使用 SSH 本地转发 `ssh -L 8787:127.0.0.1:8787 user@server`，在浏览器打开 http://127.0.0.1:8787 。不得将服务直接发布到公网。

| 角色 | 操作范围 |
| --- | --- |
| viewer | 所有已登记实例的运行报告、APP 依赖矩阵、备份检查、上线检查和任务记录 |
| operator | 另可创建备份、执行 APP 和核心升级预检 |
| admin | 另可切换站点、迁移站点数据库、启停或重启实例，要求确认 |

令牌保存在页面内存。服务端仅接收预定义操作，按单队列运行，任务记录位于 web/tasks.db，重启后未完成的任务标为 interrupted，须核实后处理。未登记任何实例时只管理当前部署。正式升级、恢复、删除和回滚使用 CLI。

API 使用 Authorization Bearer 令牌。GET /api/status 获取当前账号、操作列表及最近 40 项任务。POST /api/jobs 使用 application/json 发送例如 `{"instance":"prod","action":"backup","value":"frappe.local"}`，202 响应提供任务编号。需确认的操作额外传 confirm，格式为 实例名/动作/参数，空参数保留末尾斜杠。任务成功以最终状态 done 为准。

## 验证

在测试环境安装 packaging，执行 `python3 -m unittest discover -s tests -v` 和 `python3 -m unittest discover -s tests -p compose_smoke.py -v`。仅在独立 Docker 测试主机分别运行 `python3 tests/live.py restore`、`python3 tests/live.py upgrade` 、`python3 tests/live.py sites`、`python3 tests/live.py deploy`、`python3 tests/live.py group` 和 `python3 tests/live.py vault`（需要 restic）。这些测试会拉取镜像、创建并清理测试项目。跨物理服务器、第三方 APP、定时任务和实际业务数据需在目标环境另行验收。
