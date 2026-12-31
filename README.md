# 基础架构 RSI 托管平台

控制面使用 Django 和 SQLite，保存模板、任务、修订、消息、运行事件、制品与实验基线。Runner 在已注册机器上拉取任务；每个作业由机器管理员配置的动作执行。Python 3.11+，Runner 支持 Linux/macOS。

## 启动一个工作区

在本目录执行。首次生成 RSI_SECRET_KEY 后保存到服务环境，后续启动复用。RSI_DB 可指向持久磁盘上的 SQLite 文件，默认是本目录的 local.sqlite3。升级旧实例时先备份数据库，再执行 migrate 和 bootstrap；原任务继续引用原模板版本。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export RSI_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
python manage.py migrate
python manage.py bootstrap
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000 --insecure
```

登录 http://127.0.0.1:8000/ 。左侧提供 Agent、流程模板、机器池、Skill、自动化和待办。逐项设置说明见 [工作空间配置设计](CONFIGURATION-DESIGN.md)。可运行 `python manage.py bootstrap_workspace <staff用户名>` 生成起步配置，自动化默认停用。

在“机器池 → 注册机器”获取一次性接入令牌；也可使用 CLI 注册：

```bash
python manage.py register_machine dev01 dev
```

机器端设置 RSI_RUNNER_TOKEN，然后启动：

```bash
python runner.py --actions actions.example.json --url http://127.0.0.1:8000
```

远端机器需要 runner.py、cli_sessions.py、release_actions.py、Python、相应 CLI 和动作配置。远端 URL 使用 HTTPS；控制面 RSI_HOSTS 配置对应域名。使用“机器验证”模板创建任务，Runner 完成 check 后，在任务页验收或退回重试。开发用 runserver；部署时应在 TLS 反向代理之后运行 Django，SQLite 文件放控制机本地磁盘。默认 HTTP 请求体限制和 1 MiB 单制品上限适用于小型变更与报告。

## 看板、模板和审批

在“流程模板”页面用表单添加输入与节点，保存草稿并发布。已发布版本不可修改，复制后发布新版本；在途任务继续引用原版。看板可按当前节点分列，也可按负责人筛选。模板的 fields 生成任务表单，required 用来约束结构化输入。底层定义示例：

```json
{
  "start": "运行测试",
  "budget": 8,
  "fields": {"suite": {"label": "测试集", "type": "text", "default": "smoke", "required": true}},
  "nodes": {
    "运行测试": {"kind": "job", "pool": "dev", "action": "check", "timeout": 300,
                 "decision": "agent", "judge": "review", "success": "签收", "failure": "修订"},
    "修订": {"kind": "agent", "pool": "dev", "action": "review", "success": "运行测试", "failure": "failed"},
    "签收": {"kind": "human", "success": "done", "failure": "修订"}
  }
}
```

每个节点独立配置执行者和决策方式：自动按退出状态流转，human 等待人确认，agent 生成评判子任务，要求返回 decision（success/failure）和 reason；结论无效或依据过期会转人工复核。节点支持 approver 指定审批账号、wait_children 等待子任务、labels 选择机器、machine 指定机器、same_machine_as 回到先前节点的执行机。budget 限制总执行次数。审批记录保留正文版本与决策人。

工作区使用 Django Group：已登录成员操作所属工作区；未分组的既有账号使用默认项目。超级管理员管理所有工作区，配置由创建者管理。机器池页面配置池、标签和 slots；Runner 对应设置 --workers N。draining 停止派新作业并保留回传，enabled 控制机器凭证是否可用。

## 脚本流水线模板

流程模板也可直接是一段 Bash 脚本。在模板页选择“脚本流水线”，填写部署、就绪检查和 case 命令，设置机器池、动作名、超时、输入字段与报告路径。无需拆成多个可视节点。可点击“填入部署与 case 示例”，或使用 `examples/service-pipeline.sh` 的可执行本地 HTTP 服务示例。

Runner 使用显式允许模板脚本的动作配置，例如 `pipeline.actions.example.json`：

```json
{"pipeline": {"driver": "pipeline", "repo": "/path/to/project"}}
```

`repo` 可选。配置后，Runner 在该仓库的独立 worktree 执行；输入 `commit` 可固定提交。项目已有流水线时，模板脚本可直接调用 `./ci/deploy.sh`、`./ci/wait-ready.sh` 和 `./ci/run-cases.sh`。Runner 机器需包含 `pipeline_actions.py`、Bash、Python 和部署/测试依赖。默认 command 动作不会执行网页中的脚本。

脚本获得 `RSI_INPUTS_JSON`（结构化输入）、`RSI_TASK_FILE`（任务 JSON 文件）与 `RSI_WORKSPACE`（执行目录）。参数不会被拼接进 shell 命令。启动 Bash 时启用 `-e -u -o pipefail`；非零退出码即失败，也可选择执行后人工验收。模板发布时检查 Bash 语法，发布后脚本与模板一起固定。

使用 `trap ... EXIT` 清理服务或测试环境，使用 `trap 'exit 130' TERM INT` 响应取消。超时或取消时先向进程组发 TERM，最多等待 5 秒再强制终止。远端部署、容器和外部流水线不会自动回滚，需要脚本定义清理动作；超时返回人工复核。

报告路径按工作目录解析，每行一个文件，不能越界，同名报告不能重复；单文件最大 1 MiB。失败时仍回收已生成报告，缺失报告不会覆盖原始失败原因。日志与报告链接出现在对话中，也可在执行记录查看。

## Agent 与消息配置

Agent 页面配置职责、模型、pool/action、profile、并发数、可用成员和 Skill。任务创建时固定这些设置及 Skill 内容；新版本只影响新任务。共享范围和启用状态在领取任务时再次检查。在模板 Agent 节点选择 Agent 后，Runner 收到固定的配置；执行记录可查看版本。Skill 保存生成新版本，Agent 不会自动升级绑定。

划词评论可选择自定义复核流程，使用其中配置的 Agent。自动化页面支持固定间隔和 Webhook；同一事件编号去重，同一规则串行执行，受每日任务数预算约束。周期任务需独立运行 `python manage.py tick_automations --loop`。待办页集中显示人工验收、异常及待采纳的评论答复。

动作配置的 key 是执行时的 Agent / 动作地址。看板显示 Runner 实际发现的动作及能力。可使用以下驱动：

| 驱动 | 输入和输出 | 会话操作 |
|---|---|---|
| codex | Codex app-server JSON-RPC；追踪线程、turn、工具事件和用量 | 启动、插话、取消、在原机器与目录续接 |
| claude | Claude Code stream-json 双向消息；保留 session_id、结果与用量事件 | 启动、追加消息、取消、--resume |
| trae | CLI 2.0 exec JSONL（protocol=exec）；兼容旧版 --print JSON | 启动、取消、重试、续接；不支持运行中插话 |
| command / 固定 argv 数组 | stdin 接收任务 JSON，stdout 返回结果，stderr 记录诊断 | 启动、取消、以新尝试重试 |
| stdio | 每行一个 JSON；第一行为任务，后续行为 message；程序可持续输出 | 同上，另支持运行中收消息 |

CLI 配置可以指定 model、管理员预置的 argv 和 profiles；节点通过 settings.profile 选机器上的预设（例如工具账号、MCP 配置参数、模型或工作目录策略）。CLI 的登录和第三方工具由对应执行账户完成。配置 repo 时，Runner 为普通动作创建独立 Git worktree，inputs.commit 固定提交，保留工作目录供复核或续接；未配置仓库时使用独立目录。变更会导出 changes.patch，配置 artifacts 列表可额外收集工作目录内指定文件。部署身份与构建身份可放入不同机器池。

### 通过页面接管本机 Agent

打开“Agent → 接管本机 Agent”（`/agents/connect/`），页面发现 TRAE CLI / Codex CLI；选择项目和名称，点击“接管并验证”。平台自动创建私有 Agent、机器和对话模板，启动 Runner，并将模型验证结果保留在任务对话中。已有 `connect_trae` 注册的配置会复用，不覆盖原模型、职责或令牌。

管理员首次启用时，在控制面的启动环境配置 `RSI_LOCAL_OPERATORS=<获准的用户名，逗号分隔>` 和 `RSI_LOCAL_URL=http://127.0.0.1:8000`，执行迁移后重启控制面。默认不开启主机操作权限，普通 staff 权限不代表可控制主机；此功能仅供可信任的本机操作员。页面的“本机”是运行控制面的电脑，并非任意访问者的电脑；其他电脑使用机器池注册远端 Runner。

页面提供检查登录、官方登录 / 切换账号、提交 TRAE 授权码、重新验证、暂停和恢复。官方认证由 CLI 完成，模型凭据不保存到平台；登录链接仅允许对应官方域名，登录进程最长等待 10 分钟。切换账号会影响同一操作系统用户下的 CLI。状态每 4 秒更新，分别显示 Runner 心跳、CLI 登录与真实模型验证，不把已登录视为模型已可用。

暂停只停止领取新任务，正在执行的任务继续完成。Runner 独立运行，控制面重启不会主动结束它；电脑重启后在页面点击“连接 / 恢复接管”。生产环境可改用系统进程管理器托管 Runner。机器令牌轮换后，需管理员同步本机令牌，页面不会静默覆盖凭据。生成的状态位于 Git 忽略的 `.runner/connections/`；此前 TRAE 接入继续使用 `.runner/local-trae/`。

### 接入本机 TRAE CLI

当前本机已升级为 CLI 2.0（`traecli 0.228.0`），动作配置使用 `"protocol": "exec"`，通过 `exec --json` 执行并解析事件流。不使用启动桌面编辑器的 `trae` 命令。模型留空时沿用本机 CLI 配置，也可通过 Agent 模型字段传入 `--model`。默认限制在 Runner 工作目录写入，并使用 `approval_policy=never`，没有添加 YOLO 或全权限绕过参数。旧版 `--print --json` 适配仅作为兼容代码保留；官方说明 CLI 1.0 已因账号升级停止可用。

```bash
python manage.py connect_trae <staff用户名> --cli /absolute/path/to/traecli
RSI_RUNNER_TOKEN="$(cat .runner/local-trae/token)" python runner.py \
  --url http://127.0.0.1:8000 --actions .runner/local-trae/actions.json \
  --state .runner/local-trae --workers 1
```

命令创建本机机器、私有 Agent、“本机 TRAE 对话”流程及一次接入验证任务。本机动作配置和平台机器令牌保存在 Git 忽略的 `.runner/local-trae/`，文件权限为 0600。CLI 模型凭据不复制进平台。

界面中也可手动创建 Agent：机器池 `local-trae`、动作 `trae`、模型留空，然后在流程 Agent 节点选择它。每个任务在独立 Runner 工作目录执行；配置本地动作的 `repo` 才会提供项目 worktree。升级现有 Runner 时备份 actions.json，再将 trae 动作的 protocol 设为 exec，并重启 Runner。

CLI 2.0 登录可用 `traecli login --personal` 发起官方网页认证，`traecli login status` 检查本地状态。登录成功不等于账号具有 CLI 权益：若模型调用返回“会员可使用 CLI 功能，请升级权益”，需要有 CLI 使用权限的账号，再在平台重试；修改本地令牌或绕过参数不能修复服务端权益限制。

适配器分别检查旧版 JSON 的 error 字段、新版 turn.failed 与退出码，避免错误当成功。CLI 原始 JSON 可能包含内部指令、工具配置或推理事件，平台只记录会话 ID、最终助手答复和必要错误，不保存这些内部内容。当前不支持任务执行中的即时插话。跨 CLI 大版本的旧会话应选择重试，创建新会话。

任务页可以定向发消息、派子任务、追问或关闭批注。CLI 收到固定版本正文、上游结果及可见消息。命令/stdio 程序输出一行 `{"type":"rsi.message","thread":"构建","to":"review","text":"冷热样本见报告"}` 可在运行中交接；Codex/Claude 最终 JSON 中的 messages 数组按同样的线程、接收者和内容投递。接收者留空表示同任务树广播。工具调用、用量和 stderr/stdout 分别保存为事件；任务页增量读取实时日志。

选中正文创建模型复核子任务。可追问、关闭、直接改文或编辑建议后采纳。模型回复支持 answer、evidence、replacement。只改了其他段且引文仍可唯一定位时，系统可以将修订应用到新版本；引文冲突时须重新选择。运行输出、单条日志和历史修订通过“审阅/批注”建立有来源的可编辑正文，原始证据仍可查。下游领取任务时会读取上游已修订的输出。

## 账号、工作区与完整工程模板

入口 `/accounts/login/` 使用个人账号登录；`/workspaces/` 创建或切换工作区、邀请成员、移除成员。
首次空库可以从 `/accounts/signup/` 初始化管理员。已有部署通过工作区所有者生成的邀请链接注册，
邀请绑定账号名称、48 小时有效且只能使用一次；已有账号也可以接受邀请。邀请不会自动发送。
`/accounts/password/` 校验旧密码并修改密码，保留当前会话，其他会话需重新登录。
普通成员无需后台 staff 权限即可使用平台；控制面本机 CLI 接管仍需明确配置本机操作员。

Agent 组入口 `/settings/agent-groups/`：选择同一工作区的 Agent 成员。模板节点和任务创建都支持
指定 Agent 或组；创建时选择可用且负载较低的成员，固定 Agent / Skill 快照。移除组成员、
停用 Agent 或撤回工作区权限会阻止待领取任务，已有执行保留日志。

要复现平台自优化，打开 `/templates/engineering/?preset=self`，选择配置了 infra-rsi 仓库的 Codex Agent、机器池及基线。预设包含健康探针的 case、本轮合入条件和最终停止条件。发布后点“用此版本创建任务 → 预览执行 → 创建并启动”。任务详情显示每轮基线、候选、部署、受测与合入提交。执行机的 Python 需安装 requirements.txt 中的依赖，或在测试命令中指定已配置好的解释器。

自定义脚本模式：从流程模板点击“创建工程模板”（`/templates/engineering/`），取消固定候选，配置目标、机器池、执行者和四段脚本，
生成可编辑草稿。检查节点后发布，再从看板按模板创建任务。工程路线：

1. 代码修改 → Agent review → 部署 → 流水线 case → 优化评估。
2. review、部署、case 或评估不通过：回滚 → 返回代码修改。
3. 优化评估通过：执行合入脚本 → 判断最终目标；达标结束，否则进入下一轮。
4. 回滚或合入异常：转人工恢复核对。超时、未知结果、无效 Agent 判断也转复核。
5. 最大尝试轮数和节点预算都限制循环，不会无限消耗。

Agent 判断节点返回 JSON 对象：`{"decision":"success","reason":"…","evidence":["…"]}`；
`failure` 走失败分支。无效 JSON、未知 decision 不能当作成功。节点设置携带职责与证据要求。
“本轮优化合格”与“最终目标达成”是两个独立判断，只有合格的版本才执行合入脚本。

工程模板的自动节点共享同一台 Runner 上的任务目录；Agent 动作配置 `repo` 后，首步创建
独立 Git worktree，下游继续使用该目录。所有自动节点必须在同一机器池。普通模板仍可为节点
指定机器，通过脚本部署到其他目标机器。任务创建可指定 Runner；排队页说明离线、动作缺失、
组权限变化、槽位或并发等原因。

工程仓库须提供真实的部署、case、合入和回滚脚本。生成页的 `./ci/*.sh` 是可编辑调用入口，
不会替你生成生产部署逻辑。回滚应能处理未部署和重复恢复，并恢复本轮开始时的已接受版本。
合入脚本应校验当前目标分支与预期基线，保留真实测量报告，不能仅凭 Agent 自述判断性能。

机器页提供 `/machines/runner.zip` 下载包，含 Runner、CLI 适配器、动作示例及安装/启动脚本，
不含账号凭据或机器令牌。目标机器需要 Python 3.10+（Linux/macOS）；解压、配置 actions.json，
执行 `bash install.sh` 写入权限 0600 的本机令牌，再执行 `bash run.sh`。远端控制面使用 HTTPS。
这里没有远端 SSH 地址或凭据，因此不会自动安装到未知机器。

## 灰度、回滚和下一轮改进

bootstrap 安装“基础设施灰度实验”模板。用 release.actions.example.json 配置 release 池：repo 指向管理员准备的本地集成仓库，merge/revert 要求 bare 仓库且已配置 Git 提交身份；root 指向目标部署目录。benchmark 的命令由机器管理员配置，分别在基线、候选的独立 checkout 中执行。它从 stdin 读取 group、sample，向 stdout 输出 `{"value": 10.0, "checks_ok": true}`。同一指标单位贯穿两组；分组、独立保留样本与测试数据由该命令按 group 选择。

创建任务的“运行参数”示例（将版本替换成仓库中真实的完整提交 ID）：

```json
{"experiment":{"scope":"nightly-build","baseline":"基线提交","candidate":"候选提交",
 "policy":{"groups":["cold","warm","holdout"],"holdout":"holdout","samples":5,"direction":"lower","gain":0.15}}}
```

评审通过后，合入动作检查候选包含基线，并以 Git 引用事务校验并快进目标分支。灰度节点在指定目录检出候选并原子切换 current 链接。评估节点运行配对样本，要求每个组的改善比例中位数达到门槛且所有 checks_ok 成立；通过后扩批并等待验收。测量命令报错、样本不足或指标退化均进入失败分支。任务页可查看各次操作、原始测量和改善比例。

恢复时按机器端部署记录还原前一个 current；仅当当前仍指向本任务部署的版本才执行。仓库回退创建一个恢复原树内容的新提交，校验分支仍指向本任务合入的提交。机器故障或超时后先核对实装状态，再决定重试或放行。内置发布驱动交付 Git 内容到版本目录；有服务重启、流量 API、数据库迁移等业务操作时，管理员可把它们定义成独立动作和恢复节点。

验收完成后点“晋升候选为基线”。SQLite 事务同时校验原基线和代数，同一基线的并行候选只有一个能晋升。随后“创建下一轮”继承已生效版本、评估规则和证据链。工作流本身的改进可在初始输入用 promote_workflow 指定待采用的模板版本 ID，完成该轮验证和晋升后，下一轮任务使用该模板。历史任务继续按原模板运行。

## 重启与验证

团队角色、恢复邮箱、实时任务进度、审批、Runner 服务与升级、备份和监控配置见
[运行维护说明](OPERATIONS.md)。本轮实现和实际验收边界见
[验收记录](ACCEPTANCE.md)，后续工作见 [实施清单](task.md)。

评论应用绑定原文档、基准版本和字符区间，并沿每一次修订映射原选区。已知的选区替换保留准确修改范围，因此两个不重叠评论可以依次应用，后一个自动调整位置。整篇编辑缺少具体编辑意图时，仅接受能明确证明未变的前后区域；改动触及选区、重复边界有歧义、删除后恢复相同文字等情况，都要求重新选择，不按全文相似文字猜测目标。

应用前展示当前版本、目标行、相邻文字和替换预览。空替换需要确认删除。服务端再次检查版本、评论状态与追问子任务，并在一个事务中保存正文修订和应用记录；相同请求重复提交只返回已有结果。原文、应用者、前后版本、目标范围和替换文字均可追溯。

机器端 --state 目录保留工作区和待回传结果；重启后重发回执，控制面按执行 ID 去重。每次领任务时会核对本机超时租约；关机或摘除的机器可由控制面定时运行 `python manage.py reconcile_runs` 补查。过期结果只归档，状态未知的外部动作由人核对。--once 用于只领取一次。

```bash
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test work -v 2
```

测试在独立 SQLite 文件和临时 Git 仓库中运行，包含真实 HTTP/子进程、成功灰度、退化回滚、并行候选晋升互斥、选区冲突和 CLI 协议测试。测试数据库默认位于系统临时目录，结束后删除；可用 `RSI_TEST_DB` 指定测试库路径。使用文件库使 LiveServer 的并发请求各持独立连接，避免内存库共享连接造成事务串扰。
