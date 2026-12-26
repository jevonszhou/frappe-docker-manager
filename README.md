# Frappe Docker Manager · v1.0.1

FDM 在 Linux 主机上通过 Docker Compose 管理 Frappe、ERPNext、第三方 APP 和多站点。本文说明当前版本的操作。参阅 [版本记录](CHANGELOG.md) 和 [生产验收手册](docs/OPERATIONS.md)。

## 安装客户端

准备 Linux x86_64、Python 3.11–3.13、Git、Docker Engine 和 Compose v2。用同一部署账户执行命令，确认 Docker 上下文、磁盘余量和网络。下载 [Release](https://github.com/jevonszhou/frappe-docker-manager/releases/tag/v1.0.1) 的两个同名附件到同一目录，校验通过后安装。

```sh
sha256sum -c frappe-docker-manager-v1.0.1.zip.sha256 &&
unzip frappe-docker-manager-v1.0.1.zip &&
cd frappe-docker-manager-v1.0.1 &&
sh install.sh
export PATH="$HOME/.local/bin:$PATH"
fdm --version
fdm --help
```

把 PATH 设置写入用户的 shell 配置以长期生效。已有客户端会备份到同目录的 fdm.bak.*，安装只替换工具。也可以从 [GitHub Packages](https://github.com/users/jevonszhou/packages/container/package/frappe-docker-manager) 提取客户端。固定版本标签为 1.0.1，latest 跟随正式发布。此镜像用于分发 CLI，ERPNext 和 Docker 运行环境另行准备。

```sh
(
  set -eu
  image=ghcr.io/jevonszhou/frappe-docker-manager:1.0.1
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
- `fdm check-update` 检查 GitHub main，`fdm self-update` 更新客户端，`--yes` 跳过确认。独立缓存位于 ~/.local/share/fdm/source。需要固定正式版时使用发布附件。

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

## 验证

在测试环境安装 packaging，执行 `python3 -m unittest discover -s tests -v` 和 `python3 -m unittest discover -s tests -p compose_smoke.py -v`。仅在独立 Docker 测试主机分别运行 `python3 tests/live.py restore`、`python3 tests/live.py upgrade` 和 `python3 tests/live.py sites`。这些测试会拉取镜像、创建并清理测试项目。跨物理服务器、第三方 APP、定时任务和实际业务数据需在目标环境另行验收。
