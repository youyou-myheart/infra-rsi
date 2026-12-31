# 团队与运行维护

工作区所有者始终是管理员。管理员可邀请、撤销邀请、移除成员和修改角色；成员可创建任务并修改自己的配置；只读成员可查看任务、日志与制品，不能执行任务或修改配置。角色降为只读后，尚未领取的任务不会继续调度。已在机器执行的任务需要管理员显式取消。

注册可填写恢复邮箱，已有账号可由管理员在 Django 用户管理页设置邮箱。密码恢复使用 Django 一次性链接，一小时过期。配置 `RSI_EMAIL_HOST`、`RSI_EMAIL_PORT`、`RSI_EMAIL_USER`、`RSI_EMAIL_PASSWORD`、`RSI_FROM_EMAIL`，默认启用 SMTP TLS。没有 SMTP 时不能实际发出恢复邮件。HTTPS 部署设置 `RSI_HTTPS=1`，并配置反向代理、`RSI_HOSTS` 和持久化的 `RSI_SECRET_KEY`。

`/operations/` 展示当前工作区离线机器、排队与待确认任务、最近 100 条操作审计。审计不保存表单正文、密码、令牌和邀请链接。`/health/` 是不含业务数据的数据库就绪探针，返回 HTTP 200 / 503。生产环境应配置外部监控访问该端点，并定期运行 `manage.py reconcile_runs` 与 `manage.py tick_automations`；后者仍负责定时任务触发。

## 执行与恢复

新建工程模板默认选中“固定候选提交并按测试报告合入”。在“流程模板 → 创建工程模板”选择“infra-rsi 健康探针自优化”，填写机器池、Agent 或 Agent 组。机器上的 Codex 动作需配置本机 Git 仓库路径，目录名与模板一致；脚本动作使用 pipeline 驱动。测试命令使用的解释器必须已安装项目依赖。创建草稿、校验发布，再点击“用此版本创建任务”，选择基线提交或引用。执行预览按机器上报的仓库名和版本能力筛选 Runner。

第一次领取时，Runner 将基线解析为提交，在本机状态目录 releases/task-任务号 下创建私有 Git 仓库。每轮先固定候选、再审查和部署，在独立检出的受测提交上执行 case。case 最后一行输出 JSON；每个条件写一行，例如 `head_ok == true`、`latency_ms <= 20`。本轮合入条件和最终停止条件独立判定；缺少字段或类型不符时停下核对。结果与提交一起保存在逐轮记录及任务页。合入使用专用分支 `rsi/task-任务号` 和原子引用更新，部署、受测提交或分支有变化时拒绝合入。原有已发布的自定义脚本模板保留原行为。

工程 Agent 在干净的 Git 工作区遇到明确的账号拒绝，且执行前后 HEAD 和工作区一致时，任务显示“等待账号授权”。完成授权后在任务页点击“验证并继续”，原机器先发起只读模型请求，再继续原节点和原轮次。旧版本首步因权益错误而排队回滚的工程，可在回滚被领取前通过此入口恢复；原机器会额外核对原工作目录和基线。现场不明时进入人工核对。

任务页每四秒更新当前节点、轮次、节点耗时、退出码及恢复提示。节点标准输出如果包含 `{"metrics":{"latency_ms":12.5}}`，任务页显示逐轮数值和差值；只有数值指标进入比较。事件日志沿用 Runner 流式回传。

工程向导提供服务部署、Python 和 Node 预设。部署前及合入前人工审批默认勾选，可分别取消。审批拒绝进入回滚。模板发布检查可达性、分支、脚本语法与 Agent 权限；实际机器能力不足仍会在任务排队原因中提示。节点连接图随表单编辑更新，实线 / 虚线分别表示成功 / 失败。

Runner 在执行前持久化在途记录；在途进程异常退出后，重启仅回传待核对结果，不自动重放外部操作。完成结果持久化后再发给控制面，网络恢复可重试回传。内置 Git 合入 / 回退使用原子引用事务和每任务每轮标记；部署在切换前持久化基线 / 候选 / 前后目录。当分支或部署已被后续任务改变时，拒绝覆盖并等待核对。

上述幂等保证适用于内置 `merge/revert/deploy/rollback` 驱动；工程向导填写的任意脚本仍须由工程提供幂等实现。控制面无法替任意脚本证明外部系统是否完成操作。人工恢复前应检查实际 Git 引用、部署链接与日志。

## Runner 安装与升级

下载 `/machines/runner.zip`，准备 `actions.json` 后运行 `bash install.sh`。配置存为权限 600 的文件，令牌不进入服务定义。

```bash
python3 runner_manage.py diagnose
python3 runner_manage.py install-service
```

安装为当前用户的 systemd / launchd 服务。Linux 用户注销后继续运行需要管理员启用 linger。诊断检查配置、CLI 命令、仓库目录、令牌权限和 HTTPS 地址；不会消费模型请求，也不替代账号权益验证。

升级前在控制面排空机器，等待任务结束，停止用户服务，下载可信控制面的新 ZIP。升级命令检查清单哈希、Runner 锁和未回传结果；保留 `actions.json`、状态和令牌，并备份旧代码：

```bash
python3 runner_manage.py upgrade --bundle /path/to/rsi-runner.zip
```

哈希清单检测损坏，不是数字签名。仅安装可信控制面下载的包。重启服务后检查控制面心跳。

从没有 `verified_run.py` 的旧版升级时，旧升级程序会拒绝新增文件。排空、停止服务后，解压可信的新包，在新包目录执行 `python3 runner_manage.py upgrade --root /原安装目录 --bundle /新包路径.zip`，再启动原服务。配置和令牌继续使用原安装目录中的文件。

## 备份与恢复演练

```bash
python manage.py backup_database /persistent/backups/rsi-20261231.sqlite3
python manage.py backup_database /persistent/restore-check.sqlite3 --restore-from /persistent/backups/rsi-20261231.sqlite3
```

采用 SQLite 在线备份 API，执行完整性检查并输出 SHA-256。目标文件必须不存在，权限为 600。恢复演练使用新路径；确认后停止控制面及 Runner，设置 `RSI_DB` 指向恢复库、执行迁移后启动，核对任务 / 机器 / 审计记录。备份包含业务数据与账号哈希，应限制访问并纳入保留策略；密钥和机器端状态需另行安全备份。

GitHub Actions 在 Python 3.10 / 3.12 上运行 Django 检查、迁移检查、全部测试和前端语法检查。运行服务使用生产 WSGI 服务器及 TLS 反向代理；开发 `runserver` 仅用于本地预览。
