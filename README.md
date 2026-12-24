# Frappe Docker Manager v0.2.13-alpha

中文 Frappe Docker 管理 CLI，MIT 许可证。Alpha 测试版，不建议直接用于生产。支持单站点、内置 MariaDB/Redis、官方镜像、自定义镜像及共享 Bench 持久化模式。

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

安装、卸载及移除 APP 时，扫描 `sites/*/site_config.json`，仅有一个站点且与部署配置一致时自动选择，无需输入站点名。卸载和移除仍需 y/N 确认（可能删除数据）。没有站点、多个站点或配置不一致时，在备份和变更前停止；本版不支持多站点管理。官方及自定义镜像模式的 `app install` / `app uninstall` 与旧式 `app-install` / `app-uninstall` 使用相同站点检查；镜像模式不能指定 APP 版本。数据库恢复仍要求输入站点名确认覆盖。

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

独立部署须选择不同 Compose 项目名和端口。官方镜像模式仅安装镜像内 APP；自定义镜像构建仍手动选择版本，未接入自动依赖规划。首次持久化部署在创建站点后调用动态安装规划。动态 APP 更新仍手动选择目标版本；镜像预置无 Git 的 Frappe/ERPNext 跳过 Git 更新。官方镜像更新 `fdm update --tag <实际标签>`；自定义镜像整体重建。持久化卷不会随镜像标签自动升级 Framework。

## 安全与恢复

停机前完成动态依赖计划，变更前备份数据库、文件及配置。Git ref 获取后核对 commit。更新本地修改默认询问，`--dirty stash` 保存跟踪及未跟踪文件，不自动恢复；`backup` 是 stash 别名，不是独立归档。记录在 `code-backups`，stash 本体在 Git 仓库。备份包含 SHA256 清单，恢复仅支持相同站点、镜像、APP 版本及加密密钥。另做独立离线备份。

`fdm doctor` 检查锁；`--lock-timeout 120` 调整等待；`--debug` 输出异常调用位置。交互仍持锁，不要删除 `.lock`。失败可能保留维护模式及停止的服务，检查 `operation.json`、站点 APP、依赖和迁移状态后人工恢复，不自动回滚。不要删除数据卷。密码保存在本地权限受限配置，不提交运行目录。

### v0.2.12-alpha 安装失败恢复

持久化模式新 APP 使用 `bench get-app --skip-assets` 下载及安装依赖，校验 Commit 后单独执行 `bench build --app APP`，并不跳过最终构建。失败记录包含阶段、原 APP 清单、版本及原运行服务。仅在尚未尝试站点安装/迁移、原 APP 清单与版本一致且 `uv pip check` 通过时尝试自动恢复原运行服务；保留原维护状态及失败源码。仍需人工验证网页、资源及业务功能；不回滚 Python/Node 环境或静态资源。

```sh
fdm doctor
fdm recover
fdm status
fdm list
```

`recover` 仅适用于具有新版完整基线的失败安装记录，不适用于旧版记录、更新、卸载或已开始站点安装的操作。旧版失败需人工确认站点 APP、依赖、原版本及迁移状态，确认无未完成变更后执行 `fdm start`、`fdm restart`，再用 `docker exec -u frappe frappe-backend-1 bench --site frappe.local set-maintenance-mode off`（容器及站点名按实际修改）。检查网页与日志。修复上游构建问题后可重新执行原安装命令，复用源码；尚无独立 `--resume`。不要删除数据卷。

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

`python3 -m unittest discover -s tests -v`（新增测试使用 packaging，测试环境需安装）。尚未完成真实 Docker 集成测试、自动回滚、多站点、跨服务器恢复、动态 Hooks、完整 Python/Node 预解析、信号恢复及交互超时。在线搜索限 GitHub 公开同名仓库（最多检查首批 30 条结果），不保证完整；直接 URL 限 HTTPS GitHub。GitHub 尚未发布。

### v0.2.13-alpha：备份恢复安全修复

- 修复公开附件后缀误匹配私有附件的问题；数据库、公开附件、私有附件及批次配置必须同批次。
- 新备份只复制本次新增文件，生成 V2 manifest；旧清单仍可验证，最新批次缺件时拒绝恢复，不静默回退。
- 仅使用清单登记且 SHA256 匹配的普通文件；检查 gzip、tar 可读性及危险归档路径/链接。
- `fdm verify-backup PATH` 离线检查清单及归档；`fdm restore PATH --dry-run` 预览并检查站点、镜像和 APP 版本，不执行恢复。实际恢复另检查加密密钥。
- 仅支持当前标准 `.sql.gz`、`.tar` 命名格式；真实 Docker 恢复及附件内容隔离仍需测试。请先在隔离测试站点验证，不要直接覆盖生产数据。
