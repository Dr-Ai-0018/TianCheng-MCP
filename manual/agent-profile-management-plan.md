# Agent profile 菜单管理计划

## 目标与范围

用户从 tc 的 E「Agent 与历史来源」进入 profile 管理，在菜单内完成新增、编辑、启用/禁用、删除和检查，无需手改 JSON。Tunnel Profile 与 Agent profile 明确区分。

支持 Codex、Claude Code、Pi；管理 tc 的注册与凭据变量绑定，不改原生 CLI 配置、不保存或显示 Key 值、不自动请求模型、不自动重启服务。Codex 选择已有原生 profile，可选独立 home；保留已有高级设置。Windows 与 Linux 菜单共用 Python 本机管理接口，远程 MCP 不开放写配置能力。

## 设计约定

1. 本机管理接口读取当前配置，复用 runtime profile / environmentRouting 校验。兼容现有 v1/v2/v3，写入 v3；未知或无效输入拒绝保存。
2. 列出内置与本机 profile，区分注册、启用和本机 CLI 可用性。内置 profile 可用本机覆盖禁用；删除也写禁用覆盖，避免意外恢复启用。编辑不允许顺带改名或更换 provider；使用新增再删除，避免隐式迁移引用。
3. 新增/编辑表单包含 provider、原生 profile 或 Pi provider/model、认证方式、Key 变量名，以及可选来源顺序与独立 MCP / Agent 目标。已存在路由可保留；更新时保留其他 profile 目标。环境路由菜单提供已注册 profile 供选择，拒绝新增未知引用。
4. 删除 profile 同时移除其路由引用；保留变量规则及其他目标，即使两个目标均为空也不删规则，避免恢复旧机制。禁用保留注册和路由，便于重新启用。
5. profile 与 launcher 联合变更使用共享配置锁、写前校验、备份、事务记录及失败回滚；中断事务需恢复后再操作，不能把部分保存报告为成功。已有配置字段与无关 profile 不丢失；并发过期编辑拒绝覆盖。
6. 只检查选定变量的可用性，不输出值；缺 Key 或来源不可读时说明原因。注册可先完成，是否具备运行条件单独显示。配置属于 next_start，运行中实例状态未知时明确标注。

## 实施步骤

- [x] Python profile 管理、校验、联合保存与恢复接口。
- [x] Windows E 菜单新增 profile 管理及表单；N 菜单目标检查。
- [x] Linux 菜单接入同一接口与表单。
- [x] 文档与针对性回归。
- [x] 用合成 examplepool 配置验证从注册、绑定已有路由到 Agent 注入；不改真实配置、不请求模型。

## 验收

覆盖新建/编辑/启停/删除、内置覆盖、v1/v2 升级、保留高级字段、已有未注册路由的修复、共享 Key 路由、失败回滚与中断恢复、并发修改拒绝、无密钥输出。验证两个菜单实际提交的数据及取消不写入，并运行相关 profile、环境路由和菜单回归。

代码完成与真实运行验收分开记录；本轮不自动提交真实 examplepool 配置、不重启服务、不发起模型调用。

## 验证记录

相关 Agent、home preflight、环境路由、配置和 Windows/Linux 菜单回归：407 passed、3 skipped。跳过原生 Linux curses/PTY 及缺少 tunnel-client 的两个 Tunnel profile 创建检查。随后补充读取期间的并发修改保护，并对最终管理接口、实际 PowerShell 表单及 Linux 菜单补跑：41 passed、1 skipped（原生 Linux curses/PTY）。

使用合成配置验证了已有悬空 examplepool 路由经菜单注册后修复、仅向选定 Agent 注入、取消不写入、v1/v2/v3 保留配置、共享 Key、启停删除、第二文件写入失败回滚、中断恢复与外部修改冲突。原生 Linux 现场操作、真实服务重启及真实模型调用未验收。
