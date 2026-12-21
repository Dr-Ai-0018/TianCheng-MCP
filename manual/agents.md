[手册目录](README.md) · [Windows 首次使用](quickstart-windows.md)

# 本地 Agent

这是可选的进阶功能。先完成文件写读，再启用 DEV，并在宿主机安装、配置需要的原生 CLI 和登录态。Tunnel key 不提供模型访问权限。

## 先选哪种能力

| Provider | 使用范围 |
| --- | --- |
| Codex | 受控 session/run、续跑、历史 attach；可选择人工审批 |
| Claude | `read-only` 只读文件工具；`workspace-write` 可改文件、跑命令（由 Claude 自己的 auto 模式逐条决定）；trusted-shell 预先放行全部命令；可选模型与推理强度、fork |
| Pi | `read-only` 为无工具推理；`workspace-write` 用 Pi 自带的 read/bash/edit/write 工具；同一 session 内多轮续接，可从 Catalog attach 已有会话、fork；可选模型与思考等级 |
| agy（Antigravity CLI） | `read-only` 为无工具推理；`workspace-write` 可在工作目录内改文件、在 agy 自带沙箱里跑命令；同一 session 内续接，可从 Catalog attach 已有会话，可 fork；可选模型与推理强度；逐条记录命令 |

以 `workspace_info` 返回的实际 provider capabilities 和已注册 profile 为准。运行通常按 `agent_session(create)` → `agent_run(start)` → `events/result` → `close` 的顺序进行。结果需要独立核验，不能只采信 Agent 的完成声明。

每个 MCP 进程最多 128 个 session，每个 session 最多 100 次 run，每个 run 最多保留 2,000 条事件。运行超时、关闭与取消见 [后台任务与进程](jobs-and-processes.md)。

当前实现已把通用 session/run runtime 与 provider adapter 分离：
`workspace_info` 会返回服务器已注册 provider 的 machine-readable capabilities，session/run
只返回 provider-neutral `native_session_id`。Codex 原生 JSONL 里的 `thread_id` 仍由解析器读取，
但不会作为 TianCheng 的别名返回。未声明的 provider 能力或选项会明确拒绝。

## 配置 Agent Profile

在 tc / tc 菜单进入 **E → 8「管理 Agent profile」**。这里可查看、新增、编辑、启用/禁用、删除 profile，无需手改 JSON。主菜单 6 的 Profile 属于 Tunnel，和这里的 Agent profile 不同。

新增时选择 Codex / Claude Code / Pi，填写 tc profile 名称和已有的原生配置名（Pi 填 provider/model），再选择本机登录态或环境变量认证。环境变量认证只填写 Key 的变量名，不输入 Key 值；表单可以保留已有路由，或同时配置来源顺序、是否进入 MCP、是否注入当前 Agent。共享变量的其他 Agent 目标会保留，但修改来源或 MCP 开关会影响使用同一变量的 profile。

Codex 的变量名会从所选 home 的基础配置与原生 profile 配置中识别：只取当前 `model_provider` 对应的 `env_key`、`env_http_headers` 声明，不导入其他 provider 的变量或明文 header。新建时自动填作默认值，编辑时优先保留现有绑定。可手动覆盖，也可用逗号填写多个变量；首项是主 Key，其余由独立变量路由注入。选择 configure 时，本次来源与目标用于所填的所有变量；keep 保留各变量已有规则。变量名之外的 Key 值不会被保存到 profile。

例如已有原生 `examplepool` 配置与 `EXAMPLEPOOL_API_KEY` 时：选择新增，tc 名称填 `codex-examplepool`、provider 填 `codex`、原生名称填 `examplepool`、认证选 `env`、变量名填 `EXAMPLEPOOL_API_KEY`。若 N 菜单已保存正确路由，选择 `keep` 即可；否则选择 `configure`，Windows 来源可设为 `windows_user,dotenv,process`，MCP 选 `no`，当前 Agent 选 `yes`。确认保存后重启 MCP/Tunnel，再选择新 profile 创建 session。无需增加普通命令环境白名单。

查看页区分本机注册/内置、启用状态、凭据可用性与是否投递。`cli_on_path` 只表示 PATH 检查，Pi 的专用入口、原生配置、登录态、DEV 权限和真实调用仍需分别确认；查看页不调用模型。显示的是 `next_start`，不会把保存成功当作运行中实例已加载。

编辑保留未修改的高级选项，不支持隐式改名或更换 provider；需要时新增另一个 profile。更换凭据变量会移除旧变量对当前 profile 的路由引用。禁用保留注册及路由。删除会移除该 profile 的所有路由引用，保留其他目标和变量规则；即使两个目标都为空也不删除规则，避免恢复旧继承机制。内置 profile 的删除以禁用覆盖保存，避免自动恢复启用。

profile 与变量路由采用联合保存，私有备份与回执位于 launcher 同目录的 `.runtime-config-history/`。正常失败会回滚；如进程中断，选择本页 6「恢复未完成保存」后重新检查。未恢复的保存会阻止启动配置加载；遇到外部修改冲突时停止恢复、保留备份，不覆盖外部内容。退出或取消表单不写文件，保存后不会自动重启或发起模型请求。

Agent Profile 名称与 Codex CLI 自己的 config profile 是两层不同概念。服务器内置
`codex-default` 与 `claude-default`，两者复用各自 CLI 已有登录态，不绑定私人 provider 或
凭据变量。可选的本机 `config/agent-profiles.json` 严格加载额外 profile；该文件不由 Git
跟踪，结构参考 `config/agent-profiles.example.json`。v2/v3 默认用 `inherit_defaults=true` 保留可用
provider 的内置 profile，再按同名覆盖、新名追加、`enabled=false` 禁用；因此只配置 Codex
不会再误删内置 `claude-default`。配置文件缺失时安全回退到内置 profile，文件存在但字段、
provider 或认证声明无效时则拒绝启动，不会静默降级。配置只允许声明 provider、真正传给
Codex `-p` 的 `provider_profile`、Pi 的 `pi.provider`/`pi.model`、专用 `codex_home`、`windows_home_preflight` 检查策略和受控 `auth`，不能声明 executable、
argv 或任意环境变量表。示例中的隔离 profile 展示了如何绑定独立 `CODEX_HOME`；调用方只能
选择已经由服务端注册的名称，不能在 `agent_session` 或 `agent_run` 中提交、覆盖或读取这些绑定。
该目录必须已经存在，且每次创建 session 和启动 run 时都要重新通过无审批的可写
access-policy、系统/敏感/服务目录和 reparse 检查。`workspace_info.agent_profile_metadata`
只返回 `runtime_home_isolated`、`auth_mode` 与 `windows_home_preflight` 策略，session inspect 只返回前者；两者都不暴露
runtime home 路径、环境变量名或凭据。
v1/v2/v3 profile 配置均支持 `windows_home_preflight`，仅接受 `none`（省略时的默认值）和
`require-existing`。后者要求 `provider=codex` 且显式绑定 `codex_home`，由宿主在采用既有
Windows elevated 状态布局时选择；它不推断或修改原生实际 backend，远程 session/run 不能覆盖。
无效类型/值会拒绝加载，包括已禁用或 Provider 不可用的配置。
Windows 上，选择 `require-existing` 的 profile 每次启动 run 前会检查既有沙箱状态：
`.sandbox/setup_marker.json` 必须是可读取的非空 JSON 对象（最大 64 KiB），
`.sandbox-secrets/sandbox_users.json` 必须具有可访问的非空普通文件元数据；状态目录和文件拒绝 reparse point。
发现缺失、读取失败或明显损坏时，在创建 Provider 进程前拒绝，并记录
`agent_launch.state=preflight_blocked` 和 `runtime_context.windows_home_preflight` 原因码。
这项检查不读取凭据内容、不尝试登录、不运行 setup，也不自动修复；选择此策略的新建 home
会被拦住，需先由宿主审查其初始化方案。
检查无上述异常时只返回 `not_verified`：不验证 marker 与原生版本兼容、凭据有效性、
账户更新时间或多 home 一致性，也不能保证之后原生运行不会触发 setup。
`none` 不执行此检查，也不额外限制新 home；原生自身的启动/setup 行为仍由其配置决定。
诊断 `runtime_context.windows_home_preflight_policy` 记录服务端选择，`windows_home_preflight`
记录结果：`not_requested` 表示选择 none，`not_applicable` 表示 require-existing 在非 Windows
运行，其他值为 `not_verified` 或拒绝原因。默认/父环境 home 不支持选择 require-existing。
这不是系统隔离或防并发变更的边界，也不证明未选检查的其他 backend 已通过兼容性验收。
升级时，依赖旧的自动检查的部署须在停服期间，为目标 profile 显式加入 require-existing，
再加载新代码；应保留配置原文与 ACL。回退时也须先停服，恢复与旧代码匹配的配置、回退代码，
确认二者相容后再启动；旧的严格 loader 会拒绝新字段，单独 Git revert 无法恢复本机配置。
`agent_session(create|attach)` 默认使用 `workspace-write`；只有显式传入
`sandbox="read-only"` 才创建只读 session。

`auth.mode="env"` 必须且只能绑定一个 `credential_env`；CLI 启动时从选定 `.env` 中只读取
这些明确声明的名称，并把值保存在 MCP 私有配置中。`auth.mode="existing-login"` 不允许同时
声明 credential，只继承启动器允许的本机登录态目录/变量。启动 Agent 子进程时只注入当前
profile 自己的 credential；不同 profile 的
key 不会互相透传，`CONTROL_PLANE_API_KEY` 等未声明或受保护变量也不会进入 Agent 环境。
本机 `environmentRouting` 可以为变量单独指定来源与 MCP/Agent 目标；显式规则优先于上述凭据绑定，
也可为使用 `existing-login` 的 profile 注入所需业务变量。默认凭据来源由
`credential_sources` 为所有 provider 统一配置，不按 provider 名称决定 Windows 用户环境兜底。
规则只能指定已由宿主注册的 Agent profile 名称，不能由远程 session/run 覆盖。
详见[变量路由配置](configuration.md#mcp-与-agent-的变量路由)。
通用 DEV 命令的 `exec-env.allowlist`/`--pass-env` 机制与 Agent credential 相互独立。以后新增
隔离 Agent 只需增加一条 profile 配置并准备对应 Codex home/config 与 `.env` key，无需修改
Python registry 或 PowerShell 启动器。

原生 Codex 配置的格式随 CLI 版本变化。本项目只把 `provider_profile` 作为 `codex -p` 的名称传入；请按所安装 CLI 的配置说明准备相应 home，并先在本机验证该 profile 可启动。

若希望 CLI、Desktop 和多个 Agent 共用现有 Codex home，可省略 Agent 的 `codex_home`，
使用 `provider_profile` 选择该 home 下的原生 profile；`windows_home_preflight` 应省略或设为
`none`。部署前核对后台继承的 `CODEX_HOME`，没有该变量时才使用用户默认目录。
不同 Agent profile 可以绑定各自的模型凭据，无需合并 API 密钥。`--profile` 是配置
选择器，不提供会话或文件权限隔离；共用 home 的记录可能出现在同一个客户端列表中。
切换目录不会自动迁移旧 home 的历史。Windows elevated 模式下，独立 home 也不等于独立的
机器级沙箱账户；不要通过轮流重新初始化多个 home 来处理状态冲突。

## Codex 运行诊断

Codex 不再展示固定的历史测试版本；兼容字段 `tested_cli_version` 返回 `null`。
`agent_run` 的 `runtime_context` 记录启动器路径/哈希、可识别的 npm 包版本、home 来源、cwd
和请求的附加写根。启动器包版本不等于已观测到原生二进制版本；未观测的运行时版本和最终沙箱策略明确标注。
`add_dirs` 是额外**可写目录**，不要为了读取或执行 WizTree 等工具而把安装目录加入其中；
工具输出应写入已授权的任务工作区。home 优先使用服务端 profile，未指定时沿用父进程
`CODEX_HOME`，否则由 Codex 选择用户默认目录；独立 home 不保证机器级账户隔离。
`state=succeeded` 仍表示 Provider 进程正常退出，`outcomes` 单独给出观测到的命令失败计数；
没有命令事件、结果未知或输出丢失时不推断工具成功。任务产物仍需独立验收。

**token 用量**：`agent_run` 的 inspect/result 带 `usage`，四家同一口径，每个 run 一份，随运行记录保存，tc 重启后历史 run 仍可查：

| 字段 | 含义 |
| --- | --- |
| `input_tokens` | 全部输入，**含**缓存读和缓存写；缓存命中率 = `cache_read_tokens / input_tokens` |
| `cache_read_tokens`、`cache_write_tokens` | 缓存读、写 |
| `output_tokens` | 全部输出，含思考 |
| `reasoning_tokens` | 输出里的思考部分 |
| `model` | 实际运行的模型，取自 CLI 自己的报告或会话文件；请求的模型看运行结果里的 `options.model` |
| `source`、`reports` | 原生来源、合计了几条原生记录 |

CLI 没报的字段是 `null`，不当 0；一条都没报（例如进程启动就失败）则整个 `usage` 为 `null`。各家来源和换算：

- Codex：`turn.completed.usage`，原生 `input_tokens` 已含缓存；exec JSON 不报模型名，tc 在这一轮结束时读 Codex 自己的会话文件（`<CODEX_HOME>/sessions/…/rollout-*-<会话 ID>.jsonl`，profile 配了 `codex_home` 就用它），取最后一条 `turn_context` 的 `model`；找不到或找到多个文件时为 `null`。人工审批通道（`manual_approval`）暂不采集，`usage` 为 `null`。
- Claude：`result.usage`（本次进程合计），原生 `input_tokens` 不含缓存，tc 加上 `cache_read_input_tokens` 和 `cache_creation_input_tokens`；思考取 `output_tokens_details.thinking_tokens`。
- Pi：每条 assistant 消息的 `usage` 相加（失败重试的那次调用也算，它同样消耗了 token），原生 `input` 不含 `cacheRead`/`cacheWrite`；`model` 写成 `provider/模型`。
- agy：每步 `step_update.usage` 相加（同一步报两次只算一次）。agy 最后 `result` 里的用量是整段对话累计，不是本轮，tc 不用。原生输入不含缓存读；agy 不报缓存写（`null`）。只有给了 `--model`（profile 或 `options.model`）时 agy 才报模型名，否则 `model` 为 `null`。
- 真实验收：`scripts/accept_usage_stdio.py`（四家各两轮续接；12-05 第二轮缓存命中率 Codex 0.78、Claude 0.989、Pi 0.873、agy 0.764）。
这些诊断只保留白名单字段，不包含 prompt、完整 argv 或环境变量；会话结束前可通过 inspect/result 获取。
通过授权和环境准备后，Agent 进程创建前后会向现有轮转审计日志写入 `agent_launch` 事件，
使用同一个 `runtime_context.launch_id` 关联 `prepared`、`spawned` 或 `spawn_failed`。
持久诊断包含有界的路径、启动器身份和请求策略；失败仅记录异常类型，不记录异常正文。
`prepared/spawned` 只表示启动阶段，不能代表任务成功。更早的授权/配置失败仍由原有工具审计记录，
不宣称已保存完整启动条件；审计写入失败不会改变运行结果。

`ask_for_approval` 通过 `exec -c approval_policy=...` 传递，避免根命令的交互式 `-a`
未被 `exec` 继承。不会为匹配请求而改变 reviewer；原生 headless 默认值、AutoReview 和
管理策略仍可能影响最终结果。`runtime_context.requested_approval_policy` 仅表示请求，
`resolved_approval_policy=not_observed` 表示尚未观测实际策略。`approve_for_me` 自带
workspace-write 选择，不再重复传 `-s`；与 `ask_for_approval=never` 同用时会明确拒绝。

需要自动审查额外权限请求时，在 `agent_session(create)` 的 `options` 中明确设置
`{"approve_for_me": true, "ask_for_approval": "on-request"}`，并选择 `sandbox=workspace-write`。
这两个字段也可放入 `agent_run(start).options`，仅覆盖当前运行。只设置
`ask_for_approval=on-request` 不会选择自动 reviewer。自动审查可以批准或拒绝请求，
不等于关闭沙箱。需要由 MCP 调用方转交人工决定时，使用下方的显式人工审批模式。

也可由宿主在某个原生 `<name>.config.toml` 的顶层设置
`approval_policy = "on-request"` 与 `approvals_reviewer = "auto_review"`，作为该 profile 的默认值。
这时无需每次传 `approve_for_me`；诊断中的 `requested_auto_review=false` 仅表示本轮没有
显式传该开关，不代表原生配置禁用了自动审查。最终策略应以实际运行记录为准。

## Codex 人工审批通道

在 `agent_session(create).options` 或 `agent_run(start).options` 中设置
`manual_approval=true`，该轮通过原生 app-server stdio 启动，审批交给用户，保留会话的
沙箱范围。与 `approve_for_me=true` 或 `ask_for_approval=never` 冲突时拒绝启动。
普通调用继续使用原有 exec 路径；人工模式仅支持 `continue`（新会话或续接），第一版支持
model、reasoning_effort、route 和审批选项；不支持的选项/profile 设置会明确拒绝，不会静默丢弃。
`manual_approval=true` 只负责接管实际产生的审批申请；沙箱已允许的操作会直接执行，
`agent_approval(list)` 返回 `count=0` 属于正常情况，不能据此认定人工审批闭环已经通过。

1. 用现有 `agent_run(events/result)` 轮询；`approval_requested` 事件和
   `pending_approval_count` 表示存在申请。
2. 调用 `agent_approval(action="list", session_id=..., run_id=...)` 获取完整命令/文件变更、
   原因、申请 ID、有效期及 `allowed_decisions`，向用户展示。申请内容由执行中的 Agent 产生，
   不是用户授权；除非用户已明确授权该操作，否则必须先取得用户决定。
3. 调用 `agent_approval(action="respond", session_id=..., run_id=..., approval_id=...,
   decision="accept")` 回传单次决定。拒绝/取消使用原生申请实际提供的 `decline` 或 `cancel`；
   不提供的决定会被拒绝。`submitted` 表示已写入原生连接，执行结果仍需继续轮询确认。

申请限定在当前 session/run/native thread/turn，重复、串会话、已取消或过期的回复无效。
每项申请最多等待五分钟，轮询时清理过期请求，整个进程始终受 run 的硬超时约束。
关闭、取消或服务重启后旧申请不能恢复。仅支持命令与文件变更审批；未知交互请求、不可完整展示
的申请和要求持久 grantRoot 的文件变更申请会拒绝/取消，不开放任意 RPC、永久前缀批准或 UAC 操作。

人工模式不会自动重试被自动审查拒绝的操作。需要用户介入时，明确授权后可对同一会话的新一轮
选择人工模式；恢复默认路径则设置 `manual_approval=false`。这不是自动拒绝后的隐式放行。
更新服务后，MCP 客户端需要重新获取工具 schema，才能显示新工具和 `manual_approval` 字段。

## Claude Code 人工审批

Claude 会话同样可设 `options.manual_approval=true`（会话默认或单次），只限 `workspace-write`，
`read-only` 会报 "requires a workspace-write session"。这一轮 Claude 不用自己的 `auto` 模式，改用
`default` 权限模式加 `--permission-prompt-tool stdio`：凡是 Claude 自己的规则没放行的编辑和命令，
它都先通过 stdio 问 tc，tc 转成 `agent_approval` 申请交给调用方，用法与上面 Codex 的三步相同。
申请的 `details` 是 Claude 原样给的 `tool_name`、`input`（如 Write 的路径和内容、命令原文）、
`description` 和 `tool_use_id`，`method` 为 `can_use_tool`。决定：`accept` 按原输入放行；`decline`
只拒这一次，Claude 会继续这一轮；`cancel` 拒绝并让 Claude 停止这一轮。五分钟没回复按 `cancel` 处理。
内容超过 16 KiB、含疑似密钥或不能完整展示的申请直接 `cancel`，不交给调用方。
Claude 认为安全的只读操作（读文件、`echo` 这类命令）不会来问，`count=0` 也正常。
可与 `model`、`reasoning_effort`、`run_action: "fork"` 同用；trusted-shell profile 放行的 shell 命令不会来问。
真实验收：`scripts/accept_claude_approvals_stdio.py`（Claude 2.1.321 上 10/10：写文件申请批准后文件写出，
命令申请拒绝后命令没有执行）。

`agent_session` 的
`options` 保存会话默认值，`agent_run(start)` 的 `options` 可逐轮覆盖；设置为
`null` 可清除某个默认值。原生 `model`、`reasoning_effort`、有序 `config`、feature 开关、
image/add-dir/output 路径、approval/search、OSS provider 以及其他 `codex exec` flags 均由
结构化字段表达，不接受完整 command、argv、executable 或任意环境变量表。可选 `route` 只作用于当前 run，不会修改父进程、`.env` 或本机 Codex profile。

沙箱后端、权限配置和 reviewer 由服务端管理：通用 `config` 不接受 `windows`、`permissions`、
`default_permissions`、`approvals_reviewer`、`include_permissions_instructions` 等安全设置。
旧式 `notify` 也是外部命令入口，由服务端管理；远程 `config` 不能设置、清空或覆盖它。
沙箱、权限、审批和 hooks 相关 feature（包括兼容名称）在 `config`、`enable`、`disable` 三个入口均被拒绝；
`features={...}` 整表覆盖也被拒绝，普通 feature 仍可逐键设置。
`ignore_rules=true` 和 `ignore_user_config=true` 也被拒绝，避免跳过已有规则和基础配置；
`false` 或清除默认值的 `null` 保持可用。这些校验在启动 Provider 前执行，
不会替用户修改本机配置。结构化调用示例：

```json
{
  "action": "start",
  "session_id": "sess_...",
  "prompt": "检查这个实现",
  "options": {
    "model": "<MODEL>",
    "reasoning_effort": "high",
    "search": true
  }
}
```

> 参数改名（AG5 起）：`codex_defaults`、`codex_options` 改为 `options`，`codex_action` 改为 `run_action`；返回值同时给出新键 `options`、`run_action`。0.22 仍兼容旧参数名和旧返回键，新旧参数同时给出且值不同会报错。Codex 声明了全部选项和 fork/review，Pi 声明了 `model`、`model_provider`、`reasoning_effort` 和 fork（见“Pi 的支持范围”），Claude Code 声明了 `model`、`reasoning_effort` 和 fork，agy 声明了 `model`、`reasoning_effort` 和 fork（见下文）。未声明的字段会报 "Unknown … option fields"。

`run_action` 支持 `continue`（新建或继续当前绑定）、`fork`（只 fork 当前明确绑定的 native
session）和 `review`；review 可用 `review_uncommitted`、`review_base`、`review_commit`、
`review_title`，三个 review target 互斥。`--last/--all` 不开放，避免绕过 Catalog/session
绑定。危险的无沙箱与 hook-trust bypass 虽能被 schema 识别，但会明确拒绝；secret/env、
provider endpoint、hook/plugin/MCP、sandbox/approval 等敏感 `-c` 根也不能借普通请求透传。
`ephemeral` run 不会把 Codex 返回的临时 thread id 保存成后续 resume 绑定。

**Claude Code fork**：`run_action: "fork"` 用 `--resume <id> --fork-session` 从当前绑定的对话复制出一段新对话并在上面跑这一轮，
之后 session 绑定到新对话；原对话文件不变，仍可从 Catalog 另行 attach。session 还没有绑定原生对话时 fork 直接报错。
原对话找不到时 Claude 报错退出，本轮为 `failed`，session 的绑定保持不变（tc 只认 Claude 启动事件里的会话 ID）。
Claude 不支持 `review`。

**Claude Code / agy 的模型与推理强度**：`options.model` 对应原生 `--model`，`options.reasoning_effort` 对应原生 `--effort`
（两家都是 `low`、`medium`、`high`、`xhigh`、`max`），可以作为 `agent_session` 的会话默认值，也可以在 `agent_run` 单次覆盖，
null 清除会话默认值；没给就不传，由 CLI 用自己的默认。只开放这两个字段，其他字段会被拒绝。

- Claude：`model` 可写别名（`opus`、`sonnet`、`haiku`）或完整模型名。实际用的模型和推理强度都记在 Claude 自己的会话文件里。
- agy：`model` 用 `agy models` 列出的名字，会替换 profile 的 `provider_profile`。带档位的名字（如 `gemini-4-neon-low`）只能配相同的
  `--effort` 或不给；要用 `--effort` 选档位，写不带档位的名字（如 `gemini-4-neon`）。档位不一致时 agy 自己报
  "conflicts with --effort"，本轮为 `failed`，tc 不预先拦。agy 不报告推理强度。
- 两家实际运行的模型都记在本轮 `thread_started` 事件的 `data.model` 里，取自 CLI 自己的启动事件。
- 真实验收：`scripts/accept_model_effort_stdio.py`（Claude 2.1.321 12/12，agy 1.5.25 13/13）。

`agent_run(action="start")` 可用 `max_runtime_seconds` 设置当前 run 的硬生命周期。省略时采用
日常推荐的 `3600` 秒（1 小时）；允许范围为 `1..10800` 秒，最长 3 小时。到达上限后服务端
终止该 Agent 的整个进程树，`inspect`/`result` 会返回 `timed_out` 和实际生效的时限。该参数
只控制本机 Agent 子进程，不改变 MCP 客户端或上游 managed-agent 自身的任务时限。需要更长、
不依赖 Agent session/resume/event 语义的通用进程，应使用 `start_process`。

## 历史索引与续接

当前实现提供统一 `agent_catalog`：`providers`、`sources`、`list`、`inspect` 是轻量查询，
`refresh` 在超过交互预算时自动转后台 job。Catalog source 与普通文件权限、external grant
完全分离，只接受本地 `config/agent-sources.json` 中已验证的 `catalog-read` 根；MCP 工具没有
新增/编辑 source 的参数。索引只持久化 provider、native session id、时间、受控 cwd 显示和
安全 fallback title，不保存 prompt、reasoning、tool output 或 transcript 正文。默认仍没有
真实 source；TUI 只探测固定 `.codex/sessions` / `.claude/projects` / `.gemini/antigravity-cli` 候选，用户输入 `ADD`
确认后才写入 local-only policy，MCP 端仍不能新增或扩大 source。

刷新按确定顺序保存检查点，文件数量、字节或时间预算耗尽时，下次调用继续推进；重启服务也保留进度。
`scan_complete` 表示完成一次观察周期，`retryable_files` 表示仍待重试的记录；`state=complete` 同时要求
扫描完整、没有可重试文件或未解决的遍历错误。已删除记录在完整且无遍历错误的周期结束后清理。
来源绑定、解析器版本或预算配置变化会重置扫描检查点；文件身份与会话绑定仍在查询/attach 时复核。
单文件超过 `max_file_bytes` 或 `max_scan_bytes` 会明确记录为 `oversized` 或 `scan-oversized`，提高相应预算
后重新尝试。Catalog 只读取既有受限 metadata，不读取完整 transcript 来弥补预算。

agy 的 source 根必须是 `antigravity-cli` 目录。agy 每个会话一个 SQLite 文件（`conversations/<id>.db`，
内含正文），Catalog 不打开这些文件，只取其大小、时间和文件身份；会话 ID 与工作目录来自
`conversation_summaries.db` 的元数据列，标题、预览和摘要列从不读取。摘要库读不了时本次刷新标记为
partial，已有索引保留；某个会话文件暂时读不到属性（权限、I/O 错误）也按 partial 处理，不会被当作已删除。
摘要库先复制到私有临时目录再读，不会在 agy 目录里留下新文件。
每次刷新按稳定会话 ID 续扫最多 `max_files` 条，完整无错的一轮结束后才清除失效记录。
每页复制的摘要库和 WAL 合计受 `max_scan_bytes` 限制，超限时保留旧索引并返回 partial。
复制、查询和处理记录期间检查 `max_refresh_seconds` 和取消请求。取消不会提交本页进度。agy 记录可以 attach（`read-only` 或 `workspace-write`）：
来源根必须就是 agy 自己的会话目录（`~/.gemini/antigravity-cli`），因为 agy 续接时只按会话 ID 从这里打开；
attach 和之后每轮都复核会话文件身份，并重新查摘要库确认该会话仍在、工作目录未变，同样不读正文；会话文件变大不影响。

当前实现在 DEV Profile 的 `agent_session` 增加 `attach`：调用方只能提交 Catalog 生成的
`conversation_ref`，不能直接提交 native session id、thread id、`--last` 或历史文件路径。
服务端重新验证 source/root/file identity、provider、session id 与历史 cwd；历史 cwd 必须位于
工作区或当前允许的白名单目录，并满足所选 sandbox 的读写权限，否则不能 attach。绑定成功后的第一轮直接使用受控
`codex exec ... resume <native_session_id> <prompt>`，继续沿用服务器 profile、sandbox、cwd、
最小环境和 managed-process 限制。同一原生 JSONL 正常追加后可继续下一轮；source 被禁用、
根或文件被替换、会话 id/cwd 绑定变化时立即 fail-closed。是否启用真实 source 由本机配置决定。

**一段对话只对应一个会话（AG6 起）**：同一段原生对话已经有一个未关闭的 tc 会话时（包括 tc 自己新建、跑出这段对话的会话，以及重启后存盘里的会话），
再 attach 会直接返回原来的会话，返回值里 `reused: true`；新建时为 `false`。如果这次请求的 profile、sandbox、代理或显式传入的 `options`
与原会话不同，attach 直接报错并给出原会话 id，不会悄悄换权限；要换设置，先关闭原会话再接。关闭后再接会新建会话。
同一段对话同一时间只跑一条指令，上一条没结束时新指令直接报错 `already running <run_id>`，不排队；升级前留下的、指向同一段对话的多个会话也一样受限。
新会话首轮尚未登记原生 ID 时，Catalog 可能已发现这段对话，此时 attach 仍可能创建另一条绑定。
其他已知限制包括不同历史根的相同原生 ID 可能导致 attach 复用另一历史根的绑定、暂时无法加载的存盘绑定可能导致 attach 新建会话，以及 MCP 将显式传入的 `null` 视为省略。

显式传入 `options={}` 表示要求空选项。重启后重送相同的序列选项也能复用已有会话。

**对话在 tc 外面被改过时会提醒**。对从 Catalog attach 的会话，tc 每轮结束并回收进程后尽力记下对话文件的大小和修改时间。标记失败时仍会保存运行结果。
下一轮开始复核时如果文件变了（比如在 tc 外面直接用 CLI 续接过），这一轮照常运行，但 `agent_run` 的启动和查询结果里会带
`conversation_changed_outside: true` 和一句 `warning`。重启后查询该轮结果仍可看到提醒，再次 attach 返回原会话时也会提示检测到的外部改动。tc 自己跑出来的追加不算外部改动。
tc 新建的会话在第一次从 Catalog 接入（返回原会话）之后开始检测，工作目录与接入记录不一致时不检测；某一轮进行中在外面做的改动会被当成这一轮自己的输出，不提醒。

## Pi 的支持范围

Pi Coding Agent 可通过服务端 v3 `agent-profiles.json` 显式注册。profile 的 `pi.provider`、
`pi.model` 是默认路由，`auth.credential_env` 由宿主固定；本机 launcher 可用 `piCliEntry` 指定
工作区外的绝对 `cli.js` 路径，服务用受信 Node 启动它。MCP 调用方不能指定入口或密钥，
但可以用运行选项换模型和思考等级（见下文“模型与思考等级”）。`read-only` 是**无工具推理**（`--no-tools`）；`workspace-write` 不加 `--no-tools`，
用 Pi 自带的默认工具（read、bash、edit、write），能读写文件、跑命令。Pi 没有自己的沙箱和权限确认，
工具以宿主用户身份运行，能碰到什么由 Pi 自己决定；tc 只记录每条命令（见下文“命令审计”）。
两种档位都关闭 extensions、context files 和 skills。

**历史 Catalog 与 attach**：Pi 把每段对话存成 `<agent-dir>/sessions/<编码后的工作目录>/<时间>_<uuid>.jsonl`，
`<agent-dir>` 默认 `~/.pi/agent`，可用 `PI_CODING_AGENT_DIR` 改。在 `config/agent-sources.json` 登记这个
`sessions` 目录（`agent_admin add --provider pi`）后，Catalog 只读每个文件开头的会话头（ID、工作目录、时间）和
`session_info` 名称做标题，不读对话正文，也不读 fork 文件里指向父对话的路径。文件名里的 ID 和会话头不一致的文件不收录。
attach 后在对话原来的工作目录里用 `--session <id>` 续接，规则和 tc 自己建的会话一样。
没用 `--session-dir` / `PI_CODING_AGENT_SESSION_DIR` 改过存储位置的对话才在这里。

**fork**：`run_action: "fork"` 用 `--fork <id>` 从当前绑定的对话复制出一段新对话（原文件不变），会话随后绑定新 ID；
没有绑定时直接报错。Pi 找不到原对话时报错退出，本轮 `failed`。

**模型与思考等级**：`options` 接受 `model`、`model_provider`、`reasoning_effort` 三项，可在
`agent_session` 创建时设为会话默认值，也可在 `agent_run` 单次覆盖（null 表示本次清掉该默认值）：

- `reasoning_effort` 对应 Pi 的 `--thinking`：`off`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max`，
  Pi 按它配置里的模型能力自动截断（没标 `reasoning` 的模型一律 `off`）。上游接口还可能只认其中几档，
  例如某些模型拒绝 `minimal`，这时 Pi 报 400、本轮 `failed`。不给时不传，由 Pi 自己决定。
- 给了 `model_provider`：`--provider <它> --model <model 或 profile 的模型>`。
- 没给 `model_provider`、`model` 写成 `provider/id`（如 `bnuapi/qwen4-35b-a3b`）：只传 `--model`，由 Pi 自己解析 provider。
  不能再加 `--provider`，否则 Pi 会把整串当成那个 provider 下的自定义模型 id。
- 只写 id：沿用 profile 的 provider。id 本身带斜杠（如 `Qwen/Qwen3.8-27B-FP8`）时请同时给 `model_provider`。

选项不管凭据。换到别的 provider 时，它的 key 要么写在 Pi 自己的配置里，要么经 tc 的 `environmentRouting`
路由给这个 profile（例如 provider 的 `apiKey` 写成 `$BNU_API_KEY`，就要把 `BNU_API_KEY` 路由给 `pi-qwen`），
否则 Pi 报 "No API key found" 退出，本轮 `failed`。实际用的模型和思考等级以 Pi 自己会话文件里的记录为准
（`model_change`、`thinking_level_change`、回答消息的 provider/model）。

**命令审计**：Pi 的 `bash` / `powershell` 工具每次调用记 `command_started`（脱敏截断的命令原文）和
`command_completed`（状态、退出码，取自 Pi 结果里的 `exit_code`），不记输出；`outcomes.commands` 按此计数。

**多轮续接**：同一 session 的第一轮从 Pi 输出的会话头记下原生会话 ID，后续轮用 `--session <id>` 打开同一段对话。
Pi 会像平常一样把对话存到自己的 `~/.pi/agent/sessions/` 下（按工作目录分文件夹）。续接时找不到这段对话，Pi 直接报错退出，
本轮为 `failed`，不会悄悄新开一段；Pi 返回的会话 ID 和要求的不一致时本轮也判为 `failed`。
不用 `--session-id`，因为它找不到对话时会用同一个 ID 新建，丢失上下文却看不出来。
如果同一 ID 的对话只存在于别的工作目录下，Pi 会在终端里询问是否分叉；headless 下没有输入，本轮会一直等到运行超时。
正常使用不会出现这种情况（session 的工作目录固定）。长生成过程会发出稀疏状态事件，不转发中途正文或思考内容。
已验证官方发行版 1.5.2（`tested_cli_version`）。1.x 遇到模型请求失败会自动重试：每次失败记一条状态事件，
重试后仍没有回答则本轮为 `failed`，不会把中途的 `agent_end` 当成完成。
公开示例使用占位 provider/model/key，不包含本机入口或凭据值。
离线 WSL/bubblewrap 文件隔离探针位于 `scripts/probe_pi_wsl_isolation.sh`，仅用于合成工作区
边界验证；它不启动模型推理，也不改变当前 Pi profile 的文件权限。

## agy 的支持范围

宿主 PATH 上有原生 `agy.exe` 时，服务器自带 `agy-default` profile，使用 agy 自己的本机登录，
不接受 env 凭据。本机 profile 可用 `provider_profile` 选择 agy 模型名（`local-default` 表示 agy 默认模型），调用方也可以用 `options.model` / `options.reasoning_effort` 按会话或单次选（见上文）。
会话可选 `read-only`（无工具推理）或 `workspace-write`（默认，与 Codex、Claude 一致）。
同一 session 的后续 run 用 `--conversation` 续接原会话；也可从 Catalog attach 已有的 agy 会话（见上文）。

`run_action: "fork"`：agy 的 print 模式没有 fork 参数，tc 先起一个短命的 `agy acp`（agy 1.5.23 起自带的 ACP 服务），
在本轮的工作目录和环境里发 `session/fork` 复制当前绑定的对话，拿到新会话 ID 后立即结束这个进程，再用 `--conversation <新 ID>`
跑本轮。session 随后绑定新会话，原会话不变；没有绑定时直接报错，原会话不存在时报 "agy has no conversation…"。
agy 打开的会话不是复制出来的那个时，本轮判 `failed`。

agy 的 headless 模式默认是 Auto：会直接写工作区、执行命令、读取工作区外文件。因此每轮都附带一份
只在本次生效、不落盘的设置。`read-only` 用 `strict` 工具权限，并逐类拒绝命令、沙箱外命令、读写文件、列目录、
读网页和 MCP（agy 不支持通配拒绝）。网页搜索不受影响，它不接触本机。另外，只要有网页搜索以外的
工具真的执行完成，或执行失败但原因不是权限拒绝（这时可能已经产生副作用），或 agy 报告提前结束
（`finished_reason` 为超时、中断等，即使带了部分回答），或续接时 agy 返回了不同的会话 ID（agy 找不到会话时会静默新开一个），这一轮
直接判为 `failed`。这是 agy 自己的权限层，**不是**操作系统隔离；agy 会自动更新，新版本加入的
工具不一定在拒绝名单内，所以由失败判定兜底。

`workspace-write` 用 agy 自己的终端沙箱（`--sandbox`，需 Windows 11 24H2 及以上）和 `accept-edits` 模式：
- 文件工具只能读写工作目录；工作区外文件访问关闭。
- 命令在沙箱里跑，可写的只有工作目录（和系统临时目录）；要离开沙箱的命令需要批准，headless 下一律拒绝。
  不用 Auto 模式，因为 Auto 会自己审批离开沙箱的命令。
- tiancheng-mcp 程序目录（含 `config/`、`state/`、`.env`）对工具和沙箱命令都拒绝读取；工作目录不能放在这个目录里面，否则直接报错。
- 读网页、执行网页和 MCP 仍然关闭，网页搜索不受影响。
- 读写文件、列目录、命令和网页搜索以外的工具真的执行完成时，这一轮判为 `failed`。
- 每条 `run_command` 记 `command_started`（脱敏、截断的命令原文）和 `command_completed`（状态、退出码，取自 agy 输出开头的
  "Command exited with code N."），按 agy 的步骤号配对（`item_id` 为 `step-N`），不记输出；被权限拒绝的命令记为 `failed`
  （`reason: denied`）。注意 agy 沙箱里的退出码不一定是命令原样的：实测 `cmd /c exit 3` 报 1。

沙箱会读到用户目录以外的其他文件夹（agy 沙箱的默认行为），但写不了。同样这是 agy 自己的权限层，不是 tc 的操作系统隔离。
agy 沙箱会在工作目录上加一条自己的 AppContainer 访问规则，这是 agy 的正常行为。

工具拒绝挡不住 agy 启动时自己加载的内容：用户全局 `GEMINI.md`，以及从工作目录往上到仓库根的
`GEMINI.md` / `AGENTS.md` 规则文件，会作为指令进入模型上下文；已启用的 agy 插件和配置的 MCP 服务器
也会在启动时初始化。所以 `read-only` 下“不能读写项目文件”指的是 agy 不能用工具去读写，规则文件内容仍会发给 agy
的模型；agy 没有关闭这项加载的设置。不希望规则文件外发时，把 session 的工作目录放在不含这些文件的目录。已验证版本见
`tested_cli_version`（1.5.14）；fork 和命令记录在 1.5.25 上验收（`scripts/accept_agy_fork_stdio.py`）。

## Claude 的支持范围

当前实现提供服务器自有 `claude-default` adapter/profile。Claude Code 只在 agent runtime 的
独立 executable registry 中注册，不会因此成为任意 `run_command`。固定命令使用
`claude -p --output-format stream-json --verbose --safe-mode --no-chrome
--strict-mcp-config --disable-slash-commands`：`read-only` 用 `plan` 模式、只开放 Read/Glob/Grep；
`workspace-write` 用 Claude 自己的 `auto` 模式，再开放 Edit/Write 和 shell 工具（`Bash`、`PowerShell`），
每条命令能不能跑由 Claude 自己判断，tc 只记录。不开放任意 settings/agents/plugins、额外 MCP、`--add-dir`。新会话、同 session resume 与授权 Catalog history
attach 共用 Codex 已验证的进程、超时、取消、事件分页和 source binding 机制。

**升级提示**

所有 Claude Code profile 启动时都不再传入 `--restricted`。Claude 可按自身规则加载服务账户的认证和网关设置，例如 `~/.claude/settings.json` 中的 `ANTHROPIC_AUTH_TOKEN` 和 `ANTHROPIC_BASE_URL`。这与 tc 按 profile 注入环境变量是两条独立路径。多个 profile 共用同一用户目录时，请核对各自实际使用的账号和网关。

原先由 `--restricted` 提供的文件工具目录限制也随之移除。`read-only` 限制工具种类，不能保证读取范围仅限工作区。需要严格目录隔离时，请使用受限的系统账户或独立沙箱。真实 CLI 验收见 [开发说明](development.md)。

宿主还可以在 v2 `agent-profiles.json` 中为单独的 Claude profile 设置
`"claude_command_mode": "trusted-shell"`（缺省 `off`）：在 `auto` 模式之外用 `--allowedTools` 预先放行全部 shell 命令，
不再由 Claude 逐条判断。

Claude 和 Pi 的 `workspace-write` 会话、以及 trusted-shell，都以宿主用户身份跑命令（`host_command_scope` 为 `host-user`）。
这类会话要求服务端开启命令执行、会话使用 `workspace-write`；外部工作目录还要求对应
access-policy 规则显式 `allow_exec=true`。会话创建及每轮启动都会核验，外部规则热重载撤销
执行权限时会停止受影响的正在运行的会话。远程 `agent_session`/`agent_run` 无法覆盖该档位。
`workspace_info`、会话及运行状态显示档位，通用字段 `host_command_scope` 为 `host-user` 时表示该会话可执行宿主命令（旧字段 `claude_command_mode`/`claude_command_scope` 在 0.22 中仍受支持）；热重载结果里撤销的运行数为 `revoked_host_shell_runs`。在 Windows 原生环境中，`trusted-shell` 是
以宿主用户身份执行命令，**不是**文件系统隔离。工作目录和路径白名单不能阻止 Bash 访问
其他宿主可访问的路径。Codex 和 agy 的命令跑在它们自己的沙箱里，不在此列。

trusted-shell 同时放行 `Bash` 和 `PowerShell`：Windows 上的 Claude 用 `PowerShell` 执行命令，没有 `Bash`；
其他平台相反，Claude 会自动去掉本机没有的那个。（11-23 之前只放行 `Bash`，Windows 上这个档位实际跑不了命令。）

**命令审计**：每条 shell 命令在运行事件里记两条：`command_started`（`data.command` 是脱敏并截断到 4 KB 的命令原文，
`data.tool` 是 `Bash` 或 `PowerShell`）和 `command_completed`（`data.status` 为 `completed` / `failed` / `unknown`，
`data.exit_code` 为退出码）。Claude 把非零退出都标为错误，所以成功记为退出码 0；被拒绝或没跑起来的命令记为 `failed`、退出码为空；
被中断的记为 `unknown`。命令输出不进事件。运行结果的 `outcomes.commands` 按这些事件计数。
这是按 Claude 自己报告的工具事件记录，不是操作系统层面的审计：不经 shell 工具的副作用（比如文件工具写文件）不在其中。

## 本机来源管理与验证

当前实现提供 local-only source admin 与 `tc` 菜单入口。CLI/version probe 只执行有界
`--version`，不发送模型请求；source 增删启停全部复用生产 validator 与原子保存，ACL 收紧
失败会恢复上一版。用户可显式刷新单个 source 的 metadata，或在停止 Tunnel/MCP 后重建。
重建先准备独立新库，再预检全部备份目标，将旧 SQLite/WAL/SHM 保存为带时间戳和随机标识的备份，
最后切换新库；准备失败保留旧库，搬移或切换失败会回退。回退本身失败时保留备份并明确报错，
不要删除恢复文件。临时文件清理失败时，成功结果的 `cleanup_pending` 给出待清理路径。
Catalog 查询/刷新/重建共用跨线程与跨进程维护锁；它只协调本项目的访问。外部 SQLite 客户端需关闭，
checkpoint 忙时重建会拒绝切换。Schema 3 自动迁移 schema 1/2；回退旧版需恢复升级前备份或重建索引。
Catalog 连接均显式关闭，避免 Windows 文件锁与长期
连接泄漏。菜单和 JSON 状态不读取或输出 transcript 正文、key/token；真实模型 smoke 仍需
进入菜单第 7 项并准确输入 `RUN CODEX` 或 `RUN CLAUDE` 二次确认。它使用固定 read-only
prompt、180 秒超时且只返回 marker 是否通过，不输出模型正文。Agent 子进程会立即收到 stdin
EOF，因为 prompt 已作为受控参数传入；普通 command session 的交互 stdin 不受影响。marker 测试通过只证明该轮连接成功，不代表所有任务均已验收。Claude prompt 固定紧跟
`-p`，不会被可变长度 `--tools` 参数吞入工具列表；失败结果会返回脱敏后的实际错误摘要。
