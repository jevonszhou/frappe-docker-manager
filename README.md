# Frappe Docker Manager v0.2.8-alpha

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

## 版本记录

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

`python3 -m unittest discover -s tests -v`（新增测试使用 packaging，测试环境需安装）。尚未完成真实 Docker 集成测试、自动回滚、多站点、跨服务器恢复、动态 Hooks、完整 Python/Node 预解析、信号恢复及交互超时。APP 目录限内置仓库清单。GitHub 尚未发布。
