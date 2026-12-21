# 任务持久化与恢复

任务持久化默认关闭，升级二进制不会自动开启持久化。执行记录 JSONL、Agent Catalog 与运行时状态职责独立；关闭观察记录不应使任务历史和幂等失效。

## 存储契约

独立私有状态目录保存 `runtime.sqlite3` 与运行时所有者锁。数据库 schema v1 使用有界 JSON metadata 和有摘要的 JSON 结果正文，事务提交两者，不序列化 Python 对象、闭包、进程句柄或 provider 协议。SQLite 使用 DELETE rollback journal、FULL 同步；临时 journal 的峰值与数据库分别计入容量预算，不静默删除损坏数据库。

同一状态目录与工作区路径、文件系统身份绑定，单个写入者持有整个运行期的锁；每次重启生成新 generation。关闭后的旧 writer 不能提交。新的工作区不能直接使用旧状态目录；不支持的 schema 版本拒绝启动而保留原始数据。

| 本机配置项 | 初始值 | 语义 |
| --- | --- | --- |
| enabled | false | 显式启用；已有嵌入/CLI 不因升级偷偷写入新库 |
| metadata_seconds | 604800 | 活动任务持续更新，结束后保存 7 天 |
| result_seconds | 86400 | 从首次结果保存起保留 24 小时，受 metadata 生命周期约束 |
| idempotency_seconds | 604800 | 防重承诺窗口 7 天；键只保存 SHA-256，指纹不保存请求正文 |
| tombstone_seconds | 604800 | metadata 过期后另保留 7 天可解释墓碑 |
| max_records | 4096 | 跨对象种类的记录上限；不靠淘汰活动任务接收新任务 |
| result_bytes | 33554432 | 单个版本化 JSON 结果上限 32 MiB |
| database_bytes | 134217728 | 数据库上限 128 MiB；rollback journal 峰值预算另预留最多同额 |

这些是资源边界，不是所有负载下的延迟/吞吐保证。备份不自动产生，执行备份时须另外预留容量。结果 TTL、幂等窗口不得超过 metadata 窗口；容量不足明确报告，执行意图无法提交时不能悄悄退回无记录执行。

`session/run/job/process/media/artifact` 使用版本化记录类型，历史查询分页读取。运行中的旧代任务在启动恢复时变为 `interrupted`（尚未启动）或 `outcome_unknown`（已启动/可能已执行），保留上一状态与恢复原因，不自动重放。外部业务副作用与 SQLite 不构成原子事务，本版不宣称通用 exactly-once。

## 权限与结果规则

持久正文属于单独的私有结果存储，不扩大普通工作区文件读取范围。运行时适配器须重新检查当前权限/工作区/配置及来源身份，才能返回历史正文。审批、临时 grant 和签名链接不因存盘而延长有效期；原生 provider 不支持的续接仍拒绝。

### 授权范围（authority_version 2）

每个历史结果只绑定它自己用到的授权，不再使用覆盖全部规则、全部 profile 和全部 Agent 来源的全局指纹。新增无关 profile（例如新渠道）或批准无关目录，不影响已有任务和正在运行的任务。

| 结果 | 绑定范围 |
|---|---|
| Agent run | session 工作目录本身及其祖先上的访问规则，加该 session profile 的签名 |
| 受管进程 | 工作目录本身及祖先上的规则、执行开关、该命令在命令策略中的那一条 |
| 文件类 job | 该路径本身、祖先及其下方的规则，加原有目录/来源身份检查；无路径的 job 仍绑定全部规则 |
| 图片/导出 | 来源文件本身及祖先上的规则，加来源文件身份 |

拒绝时错误文本带原因码 `[reason=...]`：

| 原因码 | 含义 |
|---|---|
| `authority_rule_changed` | 覆盖该目录的访问规则被修改、禁用或收紧，或目录被替换 |
| `exec_disabled` | 进程历史产生时允许执行，现在执行已关闭 |
| `command_policy_changed` | 该命令的策略条目、预设或禁用状态变化 |
| `profile_changed` | 该 session 使用的 profile 定义或其 home 身份变化 |
| `directory_replaced` | 工作目录或结果目录被替换为另一个目录 |
| `source_changed` | 结果依赖的来源文件已变化 |
| `grant_expired` | 结果依赖本实例的临时 grant |
| `legacy_authority` | 旧格式（全局指纹）记录，一律拒绝，不迁移 |

取消正在运行的任务不受授权变化影响。真实重启验收脚本：`scripts/accept_runtime_restart.py`（真实 stdio + 真实 Codex，隔离工作区，报告写入 `.tmp/`）。

不能捕获、过期、被截断或完整性校验失败的结果分别说明，不把“数据库有 ID”当完整功能验收。原有运行中结果不因持久化上限而静默减少。已发生的业务操作遇到保存失败，应明确持久化故障，不能假装业务被回滚并自动重试。

## Agent 会话和运行

启用持久化后，原 session/run ID、原生关联、最终回复和有界事件可跨重启查询。历史任务不恢复 stdin、审批或旧 PID；未确认的启动显示 `outcome_unknown`。明确续接时重新检查 profile/home、来源、cwd 和 sandbox，再创建新 run。closed 会话保持关闭。

`agent_run_start` 可传 `idempotency_key`：承诺窗口内重试返回原 run，同键不同请求拒绝。准入写盘失败阻止启动；启动后保存失败保留执行事实并报告 `runtime_state_health`。历史按需加载，遵守已有实例会话数量上限；事件序号缺口和内容脱敏均明确标注。

## 受管进程、图片和文件结果

`start_process` 同样支持可选持久幂等键。运行意图先提交；有界 stdout/stderr 保存为脱敏投影。重启后旧 ID 的状态标注历史，`pid` 返回空，原 PID 只作为 `historical_pid` 证据；stdin/stop 拒绝，不接管可能已复用的 PID。投影输出使用独立游标语义，同时报告原始来源字节总量。

图片保存原 payload 和该次生效的预算快照，二进制/base64 内容不做字符串替换。job → media_result 可以跨重启取回原图片；文件导出保存来源身份、长度和摘要，读取时从当前授权来源重新验证原文件。原 handle 和绝对期限保持不变，重启不会续期。来源替换、授权撤销、预算收紧或句柄过期时拒绝取回；临时 grant 不恢复。文件导出返回历史范围及来源已复核标记，仍不声称客户端已完成下载。

## 本机配置、查看和备份

开发候选的 Windows `tc` 与 Linux `tc` 主菜单 S 共用任务持久化菜单：状态、分类分页列表、原 ID 查询、显式启用、保留期限/容量、一致性备份。`tc -Action persistence -Json` 仅查询。配置始终是 next_start，保存不会自动重启，不推断当前服务已启用持久化。

本机 CLI 为 `python -m tiancheng_mcp.runtime_admin --project-root <安装根> --local <本机配置> status`；`recent job --limit 50 --offset 0`、`show run <原run_id>` 查看 metadata。查看器只读打开 SQLite，不获取执行所有权、不执行启动恢复、不读结果正文。离线看到 running 只代表最后提交状态，`runtime_online=unknown`，不可据此控制 PID。

`configure '{"enabled":true}'` 或有界 JSON patch 显式保存策略；默认 disabled 不会迁移旧内存任务。原配置私有备份、前后摘要和 prepared/committed 回执位于配置旁 `.runtime-config-history`。`runtimeStateDirectory` 可在本机配置指定工作区外的独立绝对目录；省略时按安装状态根和工作区规范路径摘要派生。Windows 使用安装包对应的 state 根，Linux 使用 XDG_STATE_HOME 下的 tiancheng-mcp。不同服务必须使用不同状态根，不能共享写入锁。

`backup <私有新文件绝对路径>` 使用 SQLite 一致性快照，受时间和字节预算约束，不覆盖目标，不改变运行实例。副本保存摘要；恢复时先停止对应测试实例，将副本放到同一工作区绑定的新私有状态目录，再用匹配版本和该目录启动隔离实例。新 generation 只恢复历史数据；未完成意图转中断/不确定，不会自动执行。跨机器、工作区身份变化或 provider/home 变化不自动迁移授权。数据库/副本不支持旧版本写入；回退二进制须保留新库，用独立旧状态目录或显式关闭持久化，不能让旧程序覆盖新库。

schema v1 当前没有自动升级迁移。未知 schema、损坏、错误 ACL、绑定变化保留原文件并拒绝写入。运行 owner 启动时及后续写入间隔清理到期正文与超过墓碑窗口的记录；未完成任务和仍有效的幂等承诺不被清理。容量不足拒绝新执行意图，不自动删活动任务。

## 结果适配和恢复范围

| 对象 | 保存和查询范围 | 重新检查与限制 |
| --- | --- | --- |
| TC session | 原 ID、profile、cwd/home 身份、原生关联、关闭状态 | 目录被替换不获得续接权限；当前 profile/provider 能力仍须支持 |
| Agent run | 原 ID/归属、该 run 当时的原生 ID、终态、有界事件和最终回复 | 不使用会话后来变化的原生 ID 替代旧 run；事件序号/缺口和脱敏明确 |
| job | 原 ID、执行意图、防重关联、结构化结果或可解释的未捕获原因 | 当前策略和来源重新检查；写入/移动的历史回执不因自身产生的路径变化而自动重做 |
| managed process | 最后状态及有界 stdout/stderr 私有投影 | 不接管 PID；实时取消仍可在撤权后停止当前 owner 的任务 |
| media | 原图片 payload、预算快照、来源和原始期限 | 只对当前授权的相同来源返回；结果预算不足保存未捕获原因，实时图片仍完整返回 |
| artifact | 原不透明引用、来源身份、size/hash、原始期限 | 每次按当前权限读原文件并校验；该引用本身不授予权限，不是可重放签名 URL |
| approval/grant | 不恢复执行凭据；历史仅保留受筛选的失效事实 | 不保存 challenge、可重放 RPC 或临时授权能力 |
| MCP request ID / provider 内部请求 ID | 不当作稳定任务 ID | 应用级持久 ID 与上游协议生命周期分开 |

搜索片段额外绑定扫描到的来源文件；Python 与 ripgrep 两条路径一致。持久来源描述上限为 128 个文件和 64 KiB metadata，超出时保留当前完整结果，持久副本标为 `not_captured` 并说明预算原因。普通读取/搜索历史的目录或来源被替换、授权或历史来源政策变化时，不通过旧 ID 返回旧正文。权限指纹对集合使用稳定排序，不依赖进程哈希种子。

0.21 之前的内存任务不会因升级补造；关闭持久化时仍保留原有过期错误、输出和取消语义。测试中的合成 provider 只能验证适配与生命周期，真实 Codex/Claude/Pi 及 Linux 原生验收须分别记录。
