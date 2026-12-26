# FDM 1.0 运维与验收手册

## 支持范围

| 环境 | 验收项目 |
| --- | --- |
| Linux x86_64、Python 3.11–3.13、Docker Engine + Compose v2 | CLI 安装、文件锁、超时、日志、异常保护 |
| persistent、官方 frappe/erpnext、MariaDB、Redis | 全量备份与恢复、站点级管理、同主版本核心升级和回退 |
| 共享 Bench 多站点 | 独立站点及数据库、已部署 APP、备份、克隆、迁移包和 Host 路由 |
| official / custom 或第三方 APP | 兼容路径，按实际镜像、依赖、构建和数据做独立验收 |

验收用的版本对见 tests/live.py。跨主版本、外部数据库、多主机高可用、在线无损回退、共享 Bench 上逐站升级核心均不在本次范围内。容器配置和资产依赖上游版本，记录实际 Compose 仓库提交和镜像摘要，先在同配置副本中升级。不能以自动化测试取代生产变更审批和还原演练。

## 上线前

1. 确认执行账户、部署目录和 Docker 上下文。限制该账户权限，保护 state.json、frappe.env、站点目录、检查点及解压目录。用防火墙限制映射端口，外部仅经 TLS 代理访问，配置 Host 白名单及 WebSocket。不要输出密码到工单。
2. 从完整源码执行 `sh install.sh`。已有部署先运行 `fdm config migrate --dry-run`、`fdm doctor`、`fdm site list`。新安装使用 `fdm install --mode persistent`。记录 `fdm version`、各站点 `fdm --site NAME list`、镜像摘要及磁盘余量。保留旧工具和部署配置。
3. 对每个站点执行 `fdm --site NAME backup` 和 `fdm --site NAME backup list --verify`，将副本复制到独立挂载并核对。使用受限账户、加密传输及独立保留策略。保护备份内的数据库、附件和加密密钥。先用隔离主机做一次完整恢复并记录耗时、业务数据截止时间和文件抽检结果。
4. 执行 `fdm readiness --max-age-hours 24`。退出码 0 代表检查通过，非零需要排查。逐站检查 HTTP、数据库和用户是否重复、维护与调度标志、邮件静默及最新普通 V3 备份恢复预检。检查点不能代替日常备份。检查不验证独立副本、TLS、DNS、邮件投递或实际业务。停用站点也会报告异常。
5. 登录各站，核对公司、角色权限、财务报表、单据总数和最后编号、公开及私有附件、静态资源、实时推送、队列和调度。通过代理分别验证域名与站点的对应关系。只有业务核查完成后才开放写入。

## 变更失败与恢复

- 先阻止新请求，排空任务，记录时间、站点、当前镜像、卷名和 `fdm history --operations`。命令超时后容器内任务可能还在运行。用 `fdm doctor`、`fdm history --show ID` 核实，不要直接重跑、解锁、删卷或重启。
- 单站点核心升级前先拉取目标镜像并运行 `fdm core upgrade --tag TAG --dry-run`。切换后失败执行 `fdm core rollback ID --dry-run`。迁移尚未开始时按预检回退。迁移已开始时先保留故障现场，确认可丢弃检查点之后的写入，再运行 `fdm core rollback ID --restore-backup`。APP 更新使用对应的 `fdm app rollback ID --dry-run` 和匹配的快照。不要单独切换旧源码连接新版数据库。
- 同站恢复先用 `fdm --site NAME restore ID --dry-run` 检查。使用明确的备份编号，并在业务负责人确认数据损失窗口后执行覆盖。附件可能与现有目录合并。若需精确镜像，应在空白隔离环境重建并核对多余文件。恢复后重新检查密钥、凭据和附件。
- 整机故障时准备相同模式和源码版本的独立目标。计划迁移使用事先导出的迁移包，经独立通道核对摘要。普通 V3 批次与迁移包不同，须恢复匹配的站点配置及密钥，再做同名站恢复。不得把两个站点配置到同一数据库。验证期间关闭外联和调度，防止重复发送及记账。
- 完成修复后重新生成普通备份、复核 readiness 和业务抽检。确认旧环境无任务写入，再恢复入口。持续监测可用性、错误日志、后台积压、磁盘和最近成功备份时间。保留旧卷直至回退窗口结束。

## 复现验证

仅在临时 Linux Docker 主机执行。三个真实环境场景在同一主机上需串行执行，不能占用端口 18081。

```sh
python3 -m pip install packaging
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s tests -p compose_smoke.py -v
python3 -u tests/live.py sites
python3 -u tests/live.py restore
python3 -u tests/live.py upgrade
```
