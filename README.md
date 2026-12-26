# Frappe Docker Manager v1.0.0

中文 Frappe Docker 管理 CLI，MIT 许可证。发布范围、上线核查和故障恢复步骤见 [运维与验收手册](docs/OPERATIONS.md)。下文按版本保留旧版使用记录，发生冲突以本节和运维手册为准。

## 安装与升级

在 Linux x86_64 主机安装 Docker Engine、Compose v2、Git、Python 3.11–3.13。解压完整源码包并进入目录。

```sh
sh install.sh
export PATH="$HOME/.local/bin:$PATH"
fdm --version
# 全新部署执行
fdm install --mode persistent
```

已有部署只更新工具，不要再执行 install。先备份部署目录和卷，再执行以下检查。新部署锁定 frappe_docker 提交 2555cfab0968e35a770920191ec22b893312d19e，已有部署保留原 Compose 仓库。更早的 CLI 如果无法识别 beta 版本，可直接使用本包的安装脚本。

```sh
fdm config migrate --dry-run
fdm doctor
fdm site list
fdm readiness --max-age-hours 24
```

readiness 只读检查全部站点。没有近期普通完整备份时，请为各站点执行 `fdm --site NAME backup` 后重试。不要为通过检查而直接开启处于维护状态的站点。升级及恢复仍需要维护窗口。集中验证项目和限制见运维手册，正式部署前需在本机副本验证业务及外部接口。

## v0.4.0-beta 发布验证

在独立 Linux Docker 主机分别执行 `python3 -u tests/live.py restore` 和 `python3 -u tests/live.py upgrade`。需要 Git、Compose v2、空闲端口 18081 和足够的 Docker 空间。测试会拉取镜像，创建随机项目、测试数据库和卷，结束时清理测试项目。禁止使用生产 Docker 主机。测试覆盖数据库标记、公私文件、损坏拒绝、异地副本、迁移包及重复核心升级和回退。实测结果以对应提交的 CI 为准。

## v0.3.1-alpha 多站点测试指南

已有部署在新版源码目录执行 `sh install.sh`，不要再次执行 `fdm install`。以下示例以 frappe.local 为主站。请先在隔离环境使用测试数据演练。下文旧版本章节的单站点限制以本节为准。

### 创建、选择与删除

```sh
fdm --version
fdm site list
fdm site create b.example.com --dry-run
fdm site create b.example.com
fdm site use b.example.com
fdm list
fdm --site frappe.local list
fdm site use frappe.local
fdm site delete b.example.com --dry-run
```

建站时输入独立的 Administrator 密码。建议以小写完整域名建站。site use 仅更改当前部署的 CLI 默认站点，保存在 selected-site.json，主站、Bench 默认站点和 HTTP 路由不变。临时参数 --site 放在子命令前。多用户共用同一部署时建议显式指定站点。

删除前先取消该站点定时任务，确认备份可用，再移除 --dry-run 并输入 `DROP b.example.com`。禁止删除主站、当前站点或最后一站。删除前建立完整检查点，随后调用 Bench drop-site。保留 FDM 备份。请勿复用旧站域名和备份目录，避免混淆历史数据。

### 共享 Bench 下的 APP 和升级保护

```sh
fdm available
fdm --site b.example.com app install erpnext
fdm --site b.example.com list
fdm --site b.example.com migrate
fdm --site b.example.com app uninstall erpnext
```

多站点仅安装 Bench 已有源码和资源的 APP。检查本地静态依赖并按序安装，卸载时检查反向依赖。核对提示的站点和 APP 后输入确认短语。卸载可能删除该站业务数据。动态 Hooks 和第三方脚本的跨站副作用需要单独评估。多站点禁止直接变更共享源码、镜像、资源、核心及回滚共享版本，--site 无法绕过。需要独立版本时迁移到独立部署。start、stop、restart 仍作用于整套部署。core status 的布局检查限单站点。

操作前请在入口阻止目标站点新请求并等待后台任务结束。FDM 检查数据库和账户是否重复，按站点暂停调度并开启维护，保存完整检查点后执行 APP 变更、迁移或恢复。成功后恢复原标志，不停止共享 worker。维护模式无法中止在途任务或隔离第三方外部调用。失败后用 `fdm history --operations` 检查阶段及检查点，核对数据库、APP 和维护标志，手工修复后再开放。激活会解除维护、调度暂停和邮件静默，原本就需要停用的站点请手工恢复相应标志。

### 独立备份和同站恢复

```sh
fdm --site b.example.com backup
fdm --site b.example.com backup list --verify
fdm --site b.example.com backup schedule --at 03:10 --keep 7
fdm --site b.example.com backup status
fdm --site b.example.com restore latest --dry-run
fdm --site b.example.com backup unschedule
```

主站沿用 backups/ 和原定时器，其他站点使用 backups/by-site/站点名/，异地目标同样按站点分目录。新定时器固定 --site，旧定时器继续指向主站。latest 可能是检查点。正式恢复请用已核对的编号替代 latest，去掉 --dry-run，输入目标站点名确认覆盖。多站点要求 V3 完整备份、站点、密钥、APP、镜像和部署模式匹配，持久化模式还要核对版本锁。若附件布局或 APP 清单不符，先在隔离部署人工恢复。

### 克隆与跨服务器迁移

```sh
fdm --site frappe.local site clone test.example.com --dry-run
fdm --site frappe.local site clone test.example.com
fdm --site frappe.local site export ./frappe-transfer.zip
sha256sum ./frappe-transfer.zip
scp ./frappe-transfer.zip user@target:/secure/
# 以下命令在已初始化的目标服务器执行
sha256sum /secure/frappe-transfer.zip
fdm site import /secure/frappe-transfer.zip new.example.com --dry-run
fdm site import /secure/frappe-transfer.zip new.example.com
fdm --site new.example.com list
# 核查后才执行
fdm site activate new.example.com
```

1. 目标服务器事先准备相同部署模式、镜像标签和已安装 APP 的代码版本。按需预备额外磁盘空间。克隆预检检查源站和目标名称，导入预检还会解包校验。两者均只创建新站，不覆盖已有站点。
2. 复制前冻结源站写入并排空队列。迁移包包含数据库、公私附件、加密密钥及版本信息，配置副本剔除源数据库凭据和公共配置。包本身未加密，使用受限目录和加密传输，两端独立核对 SHA256。只导入可信来源的包，内部校验不能证明来源。迁移后按制度清理敏感副本。
3. 新站使用新数据库，保留源业务数据及账号。导入和克隆完成后保留维护、暂停调度、静默邮件。先隔离外部网络和入口，检查登录凭据、密钥解密、附件、邮件、Webhook、支付、域名和定时任务。源站自定义配置、TLS 和代理需另行配置。失败时保留现场，检查是否残留新站，不自动删库。确认新站可用后再切流，并避免两端同时调度。未提供持续同步。

### 通过域名访问

```sh
fdm site domains show
fdm site domains enable
curl -H 'Host: b.example.com' http://127.0.0.1:8000/api/method/ping
curl -H 'Host: frappe.local' http://127.0.0.1:8000/api/method/ping
# 回到固定主站
fdm site domains disable
```

enable 写入 routing.json，将 frontend 的 FRAPPE_SITE_NAME_HEADER 设为 Nginx $host，按站点名匹配。切换时仅重建 frontend，所有站点入口会短暂中断。命令失败尝试回退。show 显示配置意图。按实际端口设置 DNS 和反向代理，保留 Host 与 WebSocket 升级头，只允许已登记的域名，禁止公网直连后端和绕过代理。别名由代理改写 Host 为实际站点名。自行配置证书，分别登录核对各站点独有数据，ping 只能检查连通性。

## v0.3.0-alpha 持久化 Bench 核心升级

仅在隔离测试环境演练。支持由 FDM 管理、基于 frappe/erpnext 官方镜像、使用标准 bench-data 和 sites 命名卷的单站点 persistent 部署。升级单位是指定镜像内配套的 Bench CLI、Frappe Framework 和 ERPNext。ERPNext 镜像标签与 Frappe 版本可能不同。未安装 ERPNext 的站点不会因为切换镜像而自动安装该 APP。

### 升级工具和配置

解压完整源码后执行以下命令。原有部署不要重新运行 fdm install。

```sh
sh install.sh
export PATH="$HOME/.local/bin:$PATH"
fdm --version
fdm config migrate --dry-run
fdm doctor
fdm core status
```

- 安装器将 fdm.py 和 fdm_lib 一起打包成可执行 Python ZIP，保留 ~/.local/bin/fdm 路径及原 CLI 备份。更新源码时必须包含模块目录，不要仅复制 fdm.py。安装 CLI 不重启服务，不迁移数据库。
- 旧版无 schema_version 或版本 1 的 state.json 首先在内存中转换。只读检查不会改写配置。首次部署写操作会在锁内将原配置备份至 config-backups，随后原子写入 schema_version 2。也可以单独执行 `fdm config migrate`。重复迁移不产生新的备份。
- 兼容字段包括 site_name、project_name、http_port、image_tag、db_root_password、frappe_branch 和明确的 persistent 布尔值。保留未知扩展字段。字段冲突、未知版本、站点或模式不明确时拒绝写入。旧式 apps/env 分卷和自定义卷布局不能通过配置迁移自动转换。
- config-backups 和 core-snapshots 可能含有数据库密码，须限制访问。不要上传部署目录或在公开问题中粘贴完整配置。

### 升级前检查

先验证最新备份并独立保存异地副本。确认 Docker 所在文件系统有足够空间存放旧卷、完整站点副本、目标 Bench、构建资源和新保护备份。应停止外部写入并清空待执行队列，避免有任务跨版本运行。下例需将 TAG 设置为已确认存在且高于当前版本的同主版本标签。

```sh
fdm backup
fdm backup show latest
fdm restore latest --dry-run
fdm core status
read -r -p '目标 ERPNext 标签（vX.Y.Z） ' TAG
docker pull "frappe/erpnext:$TAG"
fdm core upgrade --tag "$TAG" --dry-run
```

预检使用本地镜像并启动一次性隔离容器读取版本和声明，不切换部署卷、不执行站点迁移。检查单站点、运行中的 backend、DB 和 Redis、命名卷与 Compose 配置、APP 清单、工作区、核心版本、依赖约束、循环依赖及 Bench 的按 APP 安装能力。预检不会实际构建第三方依赖。当前拒绝跨主版本、降级、版本无法解析、目标摘要缺失和非标准卷布局。

### 执行与验收

仅在确认停机窗口、备份和预检结果后执行。实际命令重新拉取标签并固定本次镜像摘要。若摘要变化，应取消确认并重新核查。

```sh
fdm --command-timeout 7200 core upgrade --tag "$TAG"
fdm core status
fdm doctor
fdm version
fdm list
fdm history --operations --limit 5
```

1. 输入提示中的 UPGRADE、站点名和标签。先在新卷初始化目标镜像的 Bench，复制第三方 Git APP，按依赖顺序重装依赖，核查提交、Python 依赖及实际版本，重建静态资源。此时不挂载原站点，不访问原数据库执行迁移。
2. 进入维护模式，停止原运行的相关服务，生成 V3 保护备份，保存 state.json、frappe.env 和 persistent.json 及哈希。以只读方式挂载旧站点卷，复制站点、配置、附件和备份，使用新构建的 assets。
3. 切换到固定摘要的镜像与新卷，重建 backend。核对镜像、卷、Bench CLI、APP 版本及依赖后才执行 migrate。成功后清缓存并按原运行清单重建服务，恢复原维护标记。
4. 请验证登录、ERPNext 单据、CRM、HRMS、翻译、附件及队列。配置和站点卷均须纳入运维备份。旧镜像、旧卷和构建卷不会自动清理。新卷带有 fdm.operation 标签。确认无需回退前不要 prune。

普通 APP 更新请用 `fdm app update`。持久化部署不再静默忽略 `fdm update --tag TAG` 的标签，请使用 core upgrade。非持久化模式沿用原有更新流程。

### 核心失败恢复

```sh
fdm doctor
fdm recover --dry-run
fdm history --operations
fdm history --show ID
fdm core rollback ID --dry-run
```

ID 是最近一次核心升级的维护操作编号，不能使用备份编号。准备新卷失败时现有站点不切换。进入维护后、数据库迁移前的常规异常会尝试恢复旧配置、镜像和卷，核验成功后再恢复服务。状态为 recovered 时无需重复回滚。超时或中断先核实容器任务是否已退出，再按中断流程处理。

已切换但尚未写入站点的记录，在预检允许时可执行 `fdm core rollback ID`。只要迁移已经开始，禁止仅切回旧代码。实际覆盖需要执行 `fdm core rollback ID --restore-backup` 并输入 RESTORE、站点名和编号。会先为当前状态生成保护备份，然后切回旧配置和卷，核验配套备份及密钥，再恢复数据库与附件。**升级后新增的业务数据和文件可能丢失。** 不会强制绕过 Bench 的版本保护。

只支持最近一次核心维护操作。旧镜像或卷缺失、工作区变化、版本不一致、旧配置或备份损坏、backend 无法运行或无法完成保护备份时，应保持隔离并人工核查。即使已有旧卷，也必须保留独立数据库备份。自动化测试中的 Docker 卷切换使用模拟 Bench，正式业务站点需另行完成全流程演练。

### 源码结构

| 模块 | 职责 |
| --- | --- |
| fdm.py | 命令行、版本、自更新、诊断与兼容入口 |
| fdm_lib/base.py、runtime.py | 命令执行、锁、超时、审计和操作保护 |
| fdm_lib/config.py、deployment.py | 配置迁移、Docker Compose 与部署生命周期 |
| fdm_lib/apps.py | APP 仓库、依赖选择、安装和更新 |
| fdm_lib/backups.py | 备份、恢复、定时和保留策略 |
| fdm_lib/recovery.py | 维护状态、快照和 APP 回滚 |
| fdm_lib/core.py | 持久化核心升级、镜像检查及卷切换 |

## v0.2.18-alpha 持久化 APP 更新与回滚

先在隔离的单站点 persistent 部署验证。已有部署在解压后的源码目录执行 `sh install.sh`。本版不会为历史更新补建快照。

### 先查预检和维护编号

```sh
fdm --version
fdm doctor
fdm app update crm --latest --dry-run
fdm history --operations --limit 10
fdm history --app crm
fdm history --status failed
```

`fdm history` 仍显示命令事件。回滚使用 **history --operations 第一列的维护操作编号**，与命令事件编号、备份目录编号各自独立。将下文的 ID 替换为维护操作编号。一次批量更新对应一个维护编号，统一回退同批次 APP。

在测试站点执行 `fdm app update crm --latest --dirty abort` 后，只有实际发生更新才会产生新快照。本地存在修改时先核查差异。如决定暂存，使用 `--dirty stash`。更新成功不会自动应用原有修改。

```sh
fdm history --operations --limit 5
fdm history --show ID
fdm app rollback ID --dry-run
```

查看 backup、git_changes、events、failed_phase、migration_started、migration_completed 和 manual_check。预检读取 Git、站点、备份及 Bench 能力，不切换版本、不覆盖数据。预检通过仍须保证可创建新的保护备份，且依赖可重新安装。

### 如何选择恢复路径

| 状态 | 操作与边界 |
| --- | --- |
| Git 切换失败，依赖和站点均未改动 | 工具尝试回到原分支或提交、应用本次 stash、验证并恢复服务。若状态为 recovered，请验证实际站点，不要重复回滚。 |
| 更新依赖或构建失败，站点尚未写入 | 先运行 `fdm recover --dry-run`。确认满足条件后用 `fdm app rollback ID` 或 `fdm recover`，按提示输入 ROLLBACK、站点和编号。重建旧依赖和资源，不覆盖数据库。 |
| 已经尝试迁移、迁移失败或更新成功后要回退 | 单独回退源码被拒绝。必须先核实更新后的业务写入和附件，再决定是否恢复配套备份。 |
| 快照缺失、当前提交或分支变化、有新的本地修改、新增依赖或 APP 清单变化 | 停止自动回滚，保留现场，人工核实源码、环境和数据。不要强制清空工作区。 |

**迁移后的回滚会覆盖数据库和附件。** 更新后新增的业务数据可能丢失。先停用外部写入，独立保存需要保留的数据和当前备份，核查快照时间。仅在确实需要退回该批次时执行以下命令。

```sh
fdm app rollback ID --dry-run
fdm app rollback ID --restore-backup
```

实际执行必须输入提示中的 `RESTORE 站点名 ID`。程序重新预检并创建当前状态的保护备份，按逆序恢复 Git 分支或提交及原有 stash，重新安装依赖、重建资源、运行 uv pip check，复核配套备份与站点密钥，检查复制到容器内的文件哈希后调用 Bench 恢复并迁移。不会自动强制跳过 Bench 的版本保护。回滚本身有独立维护编号和 source_id，原始更新历史保留。若本轮保护备份失败且服务已恢复，原更新记录仍可用于再次预检。

### 中断与人工核查

```sh
fdm doctor
fdm recover --dry-run
fdm history --show ID
```

未处理的更新或回滚故障会阻止 start、restart、更新、迁移、普通 restore 和清理等写操作。可查看诊断、停止服务、保留无自动清理策略的备份或复制已有备份。发生进程中断时，先按下文核实原任务已停止，再确认 pending.json 对应的命令编号。`acknowledge` 不解除维护保护。

如果必须人工修复，请在外部完成一致性检查和服务恢复。仅在确认业务数据、附件、权限、队列和前端资源均正常后，执行 `fdm recover --resolve ID --dry-run`，再执行 `fdm recover --resolve ID` 并按提示输入 RESOLVED、站点和编号。该命令要求站点与记录一致、维护已关闭、服务和 HTTP 正常、Python 依赖检查通过。它只记录人工处理结果，无法判断业务数据是否完整。不要用它绕过故障。

恢复后核查 `fdm doctor`、`fdm version`、`fdm list`、登录、公开和私有附件、CSS/JS 及后台任务。真实数据库回退必须在隔离环境演练。

### 快照范围与限制

- 保护备份完成后、切换源码前写入 snapshots/ID.json，关联站点、APP、提交、分支、工作区状态、原运行服务、维护状态及备份清单哈希。Git 仓库的 refs/fdm/ID/before 与 refs/fdm/ID/stash 保留原提交和本次暂存对象。stash 通过 apply --index 恢复，保留原 stash。忽略文件、外部仓库和未保存的编辑器内容不在快照内。
- 仅支持最近一次维护记录为当前版本生成的持久化 Git APP 更新。要求相同站点、镜像、已安装 APP、可用快照引用、未变化的原分支、干净的目标工作区及完整本地配套备份。镜像升级、Frappe 核心、跨多次维护和新增 APP 暂不支持自动回退。
- 快照不包含完整 Bench 卷或 Python/Node 虚拟环境副本，依赖按旧源码重新安装。外部依赖变化、网络故障、迁移损坏或 Bench 不可用仍可能导致回滚停止。快照、Git 引用、维护历史和保护备份不会自动清理，请监控空间。

## v0.2.17-alpha 站点备份与恢复

已有部署请在解压后的源码目录执行 `sh install.sh` 更新 CLI。升级 CLI 不会启用定时任务或自动清理。先在隔离的 Debian 测试站点验证。

### 创建并核查本地备份

```sh
fdm --version
fdm doctor
fdm backup
fdm backup list
fdm backup show latest
fdm backup list --verify
fdm restore latest --dry-run
```

默认目录为 `~/gitops/frappe/backups/`。列表第一列是 FDM 目录编号，按生成时的纳秒时间戳倒序。show 和 restore 支持编号或 latest。latest 选择最新目录，可能是维护前的保护备份。遇到损坏的最新批次会报错，不会自动选择更旧的批次。list 默认只读取清单和文件大小，--verify 逐批核对哈希和归档，较大备份耗时较长。show 校验后提供 APP 列表、文件大小和 SHA-256。

| V3 内容 | 校验和使用方式 |
| --- | --- |
| 数据库 SQL.gz、公开附件 tar、私有附件 tar | 从本次 Bench 输出的同一批次取得，完整读取归档，恢复时分别传递 |
| Bench 站点配置备份、当前 site_config.json | 核对加密密钥，不自动覆盖目标配置 |
| common_site_config.json | 留作人工重建环境时参考，不自动替换共享配置 |
| installed-apps.json、持久化模式的 apps-lock.json | 恢复前核对 APP 清单和持久化源码版本 |
| manifest.json | 记录站点、镜像、部署模式、备份类型、批次、工具版本和文件哈希 |

新备份在隐藏暂存目录校验成功后才改名发布。旧 V1/V2 清单仍可校验和恢复。备份包含凭据和加密密钥，默认没有额外加密。请限制目录访问、启用存储加密并单独保管离线副本。校验用于发现损坏，不能证明来源可信。

这是站点级备份，不包含镜像、Git 工作区、未提交修改、整个 Bench 卷或宿主机配置。日常备份不暂停业务，跨数据库和文件的严格一致性需在业务停止写入时验证。备份成功不代表已完成恢复演练。

### 复制到异地 NAS

先在 Linux 挂载异地 NAS 共享，例如挂载到 `/mnt/nas`。以下示例假设该路径本身就是挂载点。首次使用时选择一个专属空目录，确认挂载后再初始化。

```sh
DEST=/mnt/nas/fdm-frappe
mountpoint -q /mnt/nas && mkdir -p "$DEST" && fdm backup init-target "$DEST"
```

确认初始化成功后，在同一终端执行以下命令。

```sh
fdm backup copy latest --offsite "$DEST"
fdm backup run --offsite "$DEST"
fdm backup list --from-dir "$DEST" --verify
fdm restore latest --from-dir "$DEST" --dry-run
```

copy 复制已有编号，run 创建新备份后复制。目标必须是已初始化的绝对路径，并与部署目录分离。复制前检查 .fdm-target，定时任务还会核对初始化时的标识。不要在挂载缺失时重新初始化。FDM 不负责挂载或判断物理位置，普通本地目录也可以用于模拟。此版本不直接连接 S3 或 SSH。

异地副本在目标文件系统内暂存并复验后发布。同名同内容可重复验证，同名冲突停止。复制失败会返回非零，保留本地备份并跳过本轮清理。恢复挂载后使用原编号重试 copy。网络文件系统阻塞时间受系统挂载选项影响。

### 本地保留策略

```sh
fdm backup prune --keep 7 --days 30
fdm backup prune --keep 7 --days 30 --offsite "$DEST"
```

prune 默认只预览。核实清单后才使用 `fdm backup prune --keep 7 --days 30 --offsite "$DEST" --apply` 执行删除。最新 7 个普通备份与最近 30 天的备份全部保留，只有同时超出数量和时间范围的批次才可能删除。单独使用 --keep 时仅按数量保留。--days 必须配合 --keep。

- 仅管理当前站点的本地 V3 手工和定时备份。旧清单、维护保护备份 checkpoint、异地副本和容器内的 Bench 原生备份不参与删除。请单独配置 NAS 保留策略并监控磁盘。
- 指定 --offsite 时，缺少异地副本的批次继续保留，副本损坏或不一致时停止。未指定时不核查异地副本。归档损坏、V3 目录多出文件或存在异常链接时停止清理。
- **run 或 schedule 带 --keep 会在成功备份后实际清理**，无需 --apply。不希望自动删除时省略 --keep 和 --days。意外中断留下的 .building-、.copy-、.pruning- 目录不作为恢复点，请先核实再处理。

### 每日定时备份

使用执行部署的同一个 Linux 用户，确保 `~/.local/bin/fdm` 已安装，用户级 systemd 可用且有 Docker 权限。先手动验证备份和挂载。以下示例每天按服务器当地时间 02:30 创建并复制备份，默认不删除。

```sh
fdm backup schedule --at 02:30 --offsite "$DEST"
fdm backup status
```

需要自动保留策略时，重新执行 `fdm backup schedule --at 02:30 --offsite "$DEST" --keep 7 --days 30` 覆盖同一部署目录的计划。省略 --offsite 可只备份到本地。运行时等待部署锁最多 300 秒，未获得锁时本轮失败。可在 backup 前设置 --command-timeout，配置时的值会写入任务。Persistent=true 允许定时器重新激活时补跑错过的任务。

通过 `systemctl --user list-timers --all` 确认下次运行时间，通过 `journalctl --user -u 'fdm-backup-*.service' -n 100` 检查执行日志。无人登录时需要持续运行用户服务管理器，可由管理员按需启用 `loginctl enable-linger 用户名`。使用 `fdm backup unschedule` 移除当前部署的计划，保留备份数据。变更 CLI 安装路径或异地目标后应重新配置。

### 恢复演练

先用 show 确认编号，再在相同站点、镜像、APP、密钥的隔离测试环境预检。将下方 ID 替换为列表第一列的完整编号。

```sh
fdm backup show ID --from-dir "$DEST"
fdm restore ID --from-dir "$DEST" --dry-run
```

实际覆盖使用 `fdm restore ID --from-dir "$DEST"`，本地恢复可省略 --from-dir，也支持原有绝对路径。需要输入站点名确认。程序重新校验源备份，在维护模式下创建保护备份，并对 V3 恢复文件核对容器内 sha256sum 后才调用 Bench。完成后执行 `fdm doctor`，验证登录、业务记录、公开图片、私有附件下载和后台任务。迁移失败时先核查 operation.json，避免直接重新覆盖。

## v0.2.16-alpha 测试指南

以下命令用于单站点 persistent 部署。升级现有 CLI 只需在解压后的源码目录执行 `sh install.sh`。请先在隔离测试环境验证。

### 先检查版本和依赖

```sh
fdm --version
fdm doctor
fdm version
fdm app update crm --dry-run
fdm app update --all --latest --dry-run
fdm app update hrms@version-16 crm@v16.10.0 --dry-run
```

预检读取 Bench 版本、Git HEAD、工作区和远端元数据，输出候选标签、跳过原因、目标提交、执行顺序及构建策略。它会联网并在主机临时目录读取源码，不进入维护模式，不登记仓库，不 stash、安装、构建或迁移。预检不会锁定后续执行的版本，实际更新会重新解析。未指定版本的预检默认选择最新兼容正式标签，实际更新请明确使用 `--latest`，或按原有交互选择版本。

- 使用各 APP 实际 Git remote，按数字顺序筛选高于当前版本的 X.Y.Z 或 vX.Y.Z 标签。检查源码版本、Frappe 及递归 APP 约束，并核对已安装 APP 对目标版本的要求。批量选择按依赖回溯，最多尝试 100 次。候选均不兼容时可保留当前版，批量更新可能只更新部分 APP。当前版本无法解析、仓库没有正式标签时请指定已核实的分支或标签。显式指定版本允许切换到旧提交，请先核实数据库兼容性。
- 仅处理可通过 Git 更新的 APP。批量更新排除镜像预装源码及 Frappe 核心。若第三方 APP 只有 main 分支，可单独预检 `fdm app update frappe_translation --ref main --dry-run`。同一提交直接跳过，不触发备份、迁移或 stash。
- 兼容性依据静态声明及 Bench 版本。未声明的运行时要求、动态 Hooks、Node 依赖和数据库迁移仍需实测。预检不验证安装期间的网络、磁盘空间或构建结果。

### 在测试站点更新

```sh
fdm app update crm --latest --dirty abort
fdm doctor
fdm history --limit 10
```

如有本地修改，先检查差异，确定要保留时可用 `--dirty stash`。成功更新后不自动应用 stash。更新前会备份，切换时再次核对 Git 提交。

默认 `--assets auto`。新下载的 APP、带暂存修改的更新、前端文件变动、资源删除、构建配置变动及无法判定的差异均按 APP 构建。干净更新只改普通 Python 或根目录指定说明文件时，若没有 public 目录或资源链接指向正确目录，可跳过构建。hooks.py、setup.py、build.py 仍触发构建。预检显示策略，实际决定在切换后写入 operation.json 的 asset_plan。自定义构建依赖 Python 生成内容时，请使用 `fdm app update crm --latest --assets app` 强制对有变更的 APP 构建。更新后验证登录、CRM 页面、CSS/JS 加载及后台任务。

## v0.2.15-alpha 运行检查

在 Linux 测试机升级 CLI 后，先执行以下只读检查。未初始化时请用 `doctor --lock-only` 检查文件锁。

```sh
fdm --version
fdm doctor --lock-only
fdm --command-timeout 30 doctor
fdm history --limit 20
```

- `doctor` 尝试立即获取独占锁，显示最近维护状态和待确认操作，检查 backend、frontend、scheduler、两个队列、websocket、MariaDB 和两个 Redis 服务。一次性 configurator 不参与。缺失、停止、声明了健康检查但尚未健康的副本都会报错。未配置健康检查的容器只验证 running。
- 服务正常时检查站点配置中的维护标记，并通过本机发布端口携带站点 Host 请求 `/api/method/ping`。预期 HTTP 200 和 message=pong。超时 5 秒。检查不经过外部反向代理，不覆盖静态资源、后台任务和登录。检查失败返回非零。锁被占用时只报告锁和可见的写操作记录。
- 维护结束前，轮询 backend 和此前运行的受管服务，每 2 秒检查一次，等待窗口 60 秒。单次 Compose 调用另受命令超时限制。此时站点可能仍在维护模式，因此 HTTP 检查由后续 doctor 执行。
- `--lock-timeout` 控制等待部署锁的时间。全局参数 `--command-timeout 7200` 或环境变量 `FDM_COMMAND_TIMEOUT=7200` 控制每条部署 Git、Docker 或 Bench 外部命令，默认 3600 秒，范围 1 至 86400。大库备份、迁移和构建请按实测时间预留余量。工具自更新子命令独立限时 180 秒。交互输入和整个流程没有总时限。
- `events.jsonl` 追加记录命令类别、编号、PID、时间、结果、耗时和异常类型，不记录参数、输出或异常正文。history 返回最近的事件行，一次操作通常有开始和结束两行。诊断、历史、离线校验、恢复预检和工具自更新不进入该日志。日志暂不自动轮转。维护详情仍在 operation.json 和 operations/ 中，编号与命令日志独立。

### 命令中断后

Docker 客户端退出时，容器里的 Bench、Git 或数据库任务仍可能继续。写操作启动前创建 pending.json。命令超时、Ctrl+C 或进程突然退出后，残留标记会阻止同一部署目录的新写操作。不要删除 .lock 或 pending.json，不要直接重跑迁移。

1. 执行 `fdm doctor`、`fdm status`、`fdm history`。锁仍被占用时等待原操作结束。
2. 检查容器进程、数据库任务、维护模式、最近操作的 failed_phase、备份和代码版本。若中断发生在数据库写入阶段，先确认数据一致性和恢复方案。
3. 确认原任务已经停止且可安全继续后，执行 `fdm acknowledge 实际操作编号`，编号取自 doctor 的待确认操作。该命令只解除限制并记录确认，不执行恢复，也不修改维护状态。维护记录仍可能提示人工检查。
4. 按实际故障恢复后再次运行 `fdm doctor`，并验证登录、附件、静态资源和后台任务。旧版 CLI 和手工 Docker 命令不识别该保护。

## v0.2.14-alpha 测试指南

已有部署只需升级 CLI。解压到独立目录，进入包含 install.sh 的目录后按照下方“环境与升级”执行。保留原部署目录、数据卷和配置。

### 验证恢复预检

将路径替换为含 manifest.json 的实际备份目录。第一条检查命令可离线运行，第二条需要运行中的 backend。

```sh
B="$HOME/gitops/frappe/backups/实际备份目录名"
fdm verify-backup "$B"
fdm restore "$B" --dry-run
```

预检核对批次、站点、镜像、持久化 APP 版本和当前站点与两份配置中的加密密钥。均未设置密钥时视为一致。预检不会停服、备份或覆盖数据库，也不证明 SQL 可以导入。实际恢复仍需输入站点名确认，设置维护模式并暂停原运行服务后，再创建安全备份。请只在隔离环境做实际恢复，并分别下载公开、私有附件比对内容。

### 服务与失败处理

- 共享版本变更前检查单站点及站点名。多站点的站点级操作见文首。持久化核心升级使用 v0.3.0-alpha 新增的 core upgrade。
- 记录站点维护标记和运行中的 frontend、scheduler、queue-short、queue-long、websocket。成功时重启 backend，仅恢复上述原运行服务，检查运行状态并还原维护标记。不会启动上次故障中已停掉的服务。镜像更新时原已停止的服务需要后续重新创建才能切换镜像。
- 备份或恢复文件复制失败时尝试恢复原状态。已调用数据库恢复或迁移后失败，尝试维持维护模式并停止相关服务。检查安全备份路径、失败阶段和服务状态。不要直接关闭维护模式或重复迁移。
- 持久化 APP 更新在 Git 阶段失败且尚未进入依赖或站点变更时，会核对工作区、原分支和提交。条件允许时切回原版本，重新应用本次 stash 并保留 stash 副本。恢复服务前校验版本、站点 APP 清单和 Python 依赖。更新成功时不会自动应用 stash。
- 工作区冲突、暂存结果不明、批量更新已开始变更依赖、更新构建或迁移失败时，保留现场供人工检查。没有通用数据库、Python 或 Node 环境回滚。断电和强制终止可能绕过清理。
- `fdm recover` 可重试符合条件的失败安装服务恢复，或重试已确认 Git 回退且未改依赖、数据库的更新服务恢复。只处理最近记录，不重放数据库恢复，不强制覆盖本地文件。

### 查看操作记录

```sh
cd ~/gitops/frappe
python3 -m json.tool operation.json
ls -lt operations/ | head
fdm status
```

进入维护流程时生成编号，operation.json 为最近记录，operations/ 下保存各次记录。预检取消和只读命令不刷新记录。关注 failed_phase、current_app、backup、events、manual_check 和 isolation_errors。如出现隔离错误，需现场核对服务与维护状态。recovered 仅表示已尝试恢复服务，原命令仍失败。请验证登录、静态资源、后台任务和业务数据。历史记录暂不自动清理。

## 环境与升级

Linux、Python 3.11+、Git、Docker Engine、Compose V2；自定义镜像需要 BuildKit。默认部署目录 `~/gitops/frappe`，可用 `--root` 或 `FDM_ROOT` 修改。升级 CLI 不重建容器、不删除数据卷：

```sh
sh install.sh
export PATH="$HOME/.local/bin:$PATH"
fdm --version
fdm doctor
fdm status
fdm list
```

安装器备份旧 CLI。不要在已有部署目录执行 `fdm install`。公网访问需要另设 HTTPS 反向代理。

## v0.2.11-alpha：GitHub 工具安装与升级

仓库发布后，可在 Debian 上执行（无需 Docker 停机）：

```sh
mkdir -p ~/github
 git clone https://github.com/jevonszhou/frappe-docker-manager.git ~/github/frappe-docker-manager
cd ~/github/frappe-docker-manager
sh install.sh
export PATH="$HOME/.local/bin:$PATH"
fdm --version
fdm check-update
fdm self-update
```

`check-update` 获取 main 的源码版本，不安装；`self-update --yes` 明确授权非交互升级。默认询问确认。工具独立源码缓存为 `~/.local/share/fdm/source`，使用 fetch + fast-forward merge（等效于 pull --ff-only 的更新策略），检查 origin、工作区、分支及 commit；只升级更高版本，不降级。同版本的新 commit 不自动安装。版本号支持 X.Y.Z 和 X.Y.Z-alpha。main 是受信任的源码渠道，不是 Release 签名验证；发布者须先推送新版本。网络错误或本地修改时停止。安装器保留旧 CLI 备份。工具升级锁独立于部署锁，不操作 Docker 或站点。

手动更新已有源码仓库：

```sh
cd ~/github/frappe-docker-manager
git pull --ff-only origin main
sh install.sh
fdm --version
```

## v0.2.10-alpha：直接 URL 安装与在线搜索

```sh
fdm app search education
fdm app install https://github.com/frappe/education.git
fdm app install https://github.com/frappe/education --tag v16.1.0
fdm app install https://github.com/frappe/education@v16.1.0
fdm app install my_app
```

直接 URL 安装仅支持持久化模式及 HTTPS GitHub 地址；仓库名转换为小写 APP 标识（连字符转下划线），不同标识请先手动登记。显式 URL 会登记仓库，即使后续安装失败也保留登记。未知 APP（含依赖）搜索公开、非归档、非 fork 的同名仓库，优先展示 frappe 组织，必须交互确认；非交互请明确指定 URL 或提前登记。搜索不安装、不登记。使用 GitHub 公共 REST API，无需 token，受网络和限额影响。候选并非安全认证，安装前须信任源码；后续沿用正式标签、Hooks 标识和依赖预检。交互仍持锁。

## v0.2.9-alpha：Education 与仓库登记

Education 官方 v16.1.0 声明 Frappe >=16.0.0,<17.0.0，Python >=3.10，Hooks 要求 ERPNext。当前 Frappe 16.68.0 / ERPNext 16.64.0 满足已核实的声明；尚未进行 Docker 实机安装。默认自动筛选正式标签，不固定版本。

```sh
fdm app releases education
fdm app branches education
fdm app install education
fdm app install education --tag v16.1.0
fdm app registry list
fdm app registry add my_app https://github.com/OWNER/my_app
fdm app install my_app
fdm app registry remove my_app
```

自定义登记保存在部署目录 registry.json，升级 CLI 不覆盖；只允许明确的 HTTPS GitHub 仓库地址，不允许覆盖内置登记。删除登记不会卸载 APP。新增内置 Education、Builder、Drive、Gameplan、Wiki、Print Designer、Webshop、Lending；除 Education 外未逐一验证 v16 兼容性。未知仓库可在线搜索并由用户确认，或直接提供 URL。动态安装仍仅限持久化模式。

## v0.2.8-alpha：自动识别单站点

安装、卸载及移除 APP 时，扫描 `sites/*/site_config.json`，仅有一个站点且与部署配置一致时自动选择，无需输入站点名。卸载和移除仍需 y/N 确认（可能删除数据）。没有站点、多个站点或配置不一致时，在备份和变更前停止；v0.2.8 不支持多站点管理。官方及自定义镜像模式的 `app install` / `app uninstall` 与旧式 `app-install` / `app-uninstall` 使用相同站点检查；镜像模式不能指定 APP 版本。数据库恢复仍要求输入站点名确认覆盖。

## v0.2.7-alpha：自动选择正式版本

持久化模式安装新 APP 默认按数字版本从高到低查询 Git 正式标签（`vX.Y.Z` 或 `X.Y.Z`），排除 beta/rc 等预发行标签。根据目标源码的 `pyproject.toml` 中 `[tool.bench.frappe-dependencies]` 与静态 `hooks.py` 的 `required_apps` 递归检查依赖。使用现有 Bench 的 packaging 检查声明的版本约束；不兼容时尝试较旧正式标签，最多 100 次计划评估。无兼容标签、未知仓库或无法解析的声明时停止，不自动回退 main。Git 标签不等同于 GitHub Release 对象；未验证所有上游发布命名惯例。

```sh
fdm app install lms
fdm app install lms --latest
fdm app install crm --ref v16.10.0
fdm app install lms@version-16 payments@main # 仅示例，先核实兼容性
fdm app install hrms crm helpdesk
```

缺失依赖自动选择版本并先安装；已有 APP 优先保留，不自动升级或降级。已下载未安装的 LMS 可重试 `fdm app install lms`，复用源码并重新检查依赖和构建。`--latest` 与默认安装行为一致，不强制替换现有源码。显式版本可用 `--ref` / `--tag` / `--branch` 或 `APP@REF`。没有正式标签时需显式指定分支。自动选择只检查声明的 APP 约束，不能保证 Python/Node、数据库迁移及运行时兼容性。

## 部署与日常管理

```sh
fdm install --mode official
# 以下为独立空目录的替代部署方式：
fdm --root ~/gitops/frappe-test install --mode persistent
fdm --root ~/gitops/frappe-custom install --mode custom
fdm status
fdm available
fdm list
fdm version
fdm app update crm --ref v16.10.0 --dirty stash
fdm app update --all
fdm app uninstall hrms
fdm app remove hrms
fdm backup
fdm restore /实际备份目录
fdm migrate
fdm start
fdm stop
fdm restart
```

独立部署须选择不同 Compose 项目名和端口。官方镜像模式仅安装镜像内 APP；自定义镜像构建仍手动选择版本，未接入自动依赖规划。首次持久化部署在创建站点后调用动态安装规划。动态 APP 更新支持 --latest 或手动选择版本；镜像预置无 Git 的 Frappe/ERPNext 跳过 Git 更新。官方镜像更新 `fdm update --tag <实际标签>`；自定义镜像整体重建。持久化卷不会随镜像标签自动升级 Framework。

## 安全与恢复

停机前完成动态依赖计划，变更前备份数据库、文件及配置。Git ref 获取后核对 commit。更新本地修改默认询问，`--dirty stash` 保存跟踪及未跟踪文件，不自动恢复；`backup` 是 stash 别名，不是独立归档。记录在 `code-backups`，stash 本体在 Git 仓库。备份包含 SHA256 清单，恢复仅支持相同站点、镜像、APP 版本及加密密钥。另做独立离线备份。

`fdm doctor --lock-only` 检查锁；`--lock-timeout 120` 调整等待；`--debug` 输出异常调用位置。交互仍持锁，不要删除 `.lock`。失败可能保留维护模式及停止的服务，检查 `operation.json`、站点 APP、依赖和迁移状态后人工恢复，仅支持上文所列的受限回退。不要删除数据卷。密码保存在本地权限受限配置，不提交运行目录。

### v0.2.12-alpha 安装失败恢复

持久化模式新 APP 使用 `bench get-app --skip-assets` 下载及安装依赖，校验 Commit 后单独执行 `bench build --app APP`，并不跳过最终构建。失败记录包含阶段、原 APP 清单、版本及原运行服务。仅在尚未尝试站点安装/迁移、原 APP 清单与版本一致且 `uv pip check` 通过时尝试自动恢复原运行服务；保留原维护状态及失败源码。仍需人工验证网页、资源及业务功能；不回滚 Python/Node 环境或静态资源。

```sh
fdm doctor
fdm recover
fdm status
fdm list
```

v0.2.12 的安装恢复规则仍适用，更新恢复范围见上文。旧版失败需人工确认站点 APP、依赖、原版本及迁移状态，确认无未完成变更后执行 `fdm start`、`fdm restart`，再用 `docker exec -u frappe frappe-backend-1 bench --site frappe.local set-maintenance-mode off`（容器及站点名按实际修改）。检查网页与日志。修复上游构建问题后可重新执行原安装命令，复用源码；尚无独立 `--resume`。不要删除数据卷。

## 版本记录

- 0.2.12-alpha：分离 APP 下载与构建、阶段记录、受限的安装失败服务恢复及 recover 命令。

- 0.2.11-alpha：GitHub main 版本检查、独立源码缓存及工具自更新。
- 0.2.10-alpha：直接 URL 安装、未知 APP 与依赖在线搜索、README 同步。
- 0.2.9-alpha：Education 与自定义仓库登记。

- 0.2.8-alpha：自动识别单站点、卸载改用 y/N 确认、镜像模式命令统一、README 同步。
- 0.2.7-alpha：自动正式标签排序、递归兼容候选搜索、缺失依赖自动安装、复用未安装源码、README 重写。
- 0.2.6-alpha：递归依赖声明、Payments、反向依赖保护、操作记录。
- 0.2.5-alpha：锁等待、doctor、debug。
- 0.2.4-alpha：Bench 5.32 位置参数、CLI 版本及升级备份。
- 0.2.3-alpha：自主选择版本、Git stash。
- 0.2.2-alpha：已知依赖映射（历史版本曾固定 CRM 标签，现已取消）。
- 0.2.1-alpha：无 Git 镜像 APP 兼容、单 APP requirements、依赖检查。
- 0.2.0-alpha：持久化 Bench 模式。

## 测试与限制

`python3 -m unittest discover -s tests -v`（新增测试使用 packaging，测试环境需安装）。跨物理服务器恢复、动态 Hooks、完整 Python/Node 预解析、信号恢复及交互超时仍需专项验证。在线搜索限 GitHub 公开同名仓库（最多检查首批 30 条结果），不保证完整；直接 URL 限 HTTPS GitHub。请按已验收的提交部署。

### v0.2.13-alpha：备份恢复安全修复

- 修复公开附件后缀误匹配私有附件的问题；数据库、公开附件、私有附件及批次配置必须同批次。
- v0.2.13-alpha 只复制本次新增文件并生成 V2 manifest；旧清单仍可验证，最新批次缺件时拒绝恢复，不静默回退。
- 仅使用清单登记且 SHA256 匹配的普通文件；检查 gzip、tar 可读性及危险归档路径/链接。
- `fdm verify-backup PATH` 离线检查清单及归档；`fdm restore PATH --dry-run` 预览并检查站点、镜像和 APP 版本，不执行恢复。自 v0.2.14-alpha 起预检也检查加密密钥。
- 仅支持当前标准 `.sql.gz`、`.tar` 命名格式；恢复后务必复核附件内容。请先在隔离测试站点验证，不要直接覆盖生产数据。

## 生产版验收计划

| 阶段 | 进入下一阶段前的验证重点 |
| --- | --- |
| v0.2.15-alpha | Linux 并发锁、超时中断、异常日志、Compose 服务恢复、真实站点 ping |
| v0.2.16-alpha | APP 标签与依赖约束、版本冲突、资源构建和前端访问 |
| v0.2.17-alpha | 定时和异地备份、保留策略、备份损坏与隔离恢复演练 |
| v0.2.18-alpha | APP 回退、依赖及数据库变动边界、失败历史和人工恢复 |
| v0.3.0-alpha | 模块化、安装升级兼容、持久化 Bench 核心升级演练 |
| v0.3.1-alpha | 多站点隔离、迁移、克隆及密钥与附件一致性 |
| v0.4.0-beta | 真实 Frappe 环境端到端测试、故障注入、重复升级和稳定性验证 |
| v1.0.0 | 前述验证通过，记录支持矩阵、已知限制和可复现的恢复流程后发布 |

Linux 测试环境安装 packaging 后执行以下命令。第二项会拉取 Alpine 镜像并创建随机项目名的临时容器，仅验证 Compose 状态解析和服务生命周期。请另用隔离的 Frappe 部署验证真实站点。

```sh
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s tests -p compose_smoke.py -v
```
