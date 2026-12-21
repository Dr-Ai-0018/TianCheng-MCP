[手册目录](README.md) · [Windows 首次使用](quickstart-windows.md)

# Linux 使用说明

## Linux 本地 stdio

在 Linux 上使用 Python 3.13 与 `uv`，将工作区放在源码或安装目录之外：

```sh
uv sync --frozen
./run-mcp.sh --workspace /absolute/path/to/workspace
```

这是前台 stdio 进程，由 MCP 客户端关闭输入流或 Ctrl+C 结束；不启动后台服务。
也可以安装构建后的 wheel，再运行 `tiancheng-mcp --workspace ...`。默认 SAFE
模式无需 Tunnel 或模型 API key；`--allow-exec`、外部授权和 Agent 能力需要单独启用。
Linux 默认从 `~/.config/tiancheng-mcp` 读取服务配置，
在 `~/.local/state/tiancheng-mcp` 保存审计与 Catalog 状态；设置
`XDG_CONFIG_HOME` 或 `XDG_STATE_HOME` 后，分别改用该目录下的 `tiancheng-mcp` 子目录。
服务自有目录必须由当前用户持有且权限为 `0700`。可以通过命令行参数逐项指定
独立配置路径。Linux 上的工作区文件仍服从运行用户的系统权限，服务不会改写整棵
工作区的权限。Agent 验收需要宿主事先配置可用的原生 CLI 和模型凭据。

Agent 真实验收入口与隔离要求见 [开发说明](development.md)。

## Linux Tunnel 运行

以下脚本管理默认 SAFE Tunnel；客户端负责进程启动、状态和停止，不设置开机自启。

先把 [示例配置](../config/tunnel.linux.example.json) 复制到**工作区外**的私有目录，
填写绝对路径、现有 Tunnel ID 和别名。`runtime_root`、审计及配置路径都应在
MCP 工作区外；`client` 指向已核验的 Linux `tunnel-client` 可执行文件，
`python` 指向安装了本项目的 Python。`key_file` 是仅由运行用户持有且不允许组/其他用户
访问的普通文件，内容为单行 `CONTROL_PLANE_API_KEY=...`；不要把 key 写进 JSON、
命令参数、仓库或工作区。运维脚本只输出选定的运行状态字段，不输出客户端原始日志。

```sh
python3 scripts/linux_tunnel_runtime.py connect --config /absolute/private/tunnel.json
python3 scripts/linux_tunnel_runtime.py status  --config /absolute/private/tunnel.json
python3 scripts/linux_tunnel_runtime.py stop    --config /absolute/private/tunnel.json
```

`connect` 创建或复用该别名，`status` 应显示 `runtime_state=ready` 且
`process_running=true`、`ready=true`；`stop` 应显示 `runtime_state=stopped`。
需恢复时再次运行 `connect`。脚本将 Tunnel 的 XDG 配置、状态和数据隔离在
`runtime_root` 下。Tunnel 连接成功不代表真实 Agent 或 DEV 能力已验收。

## tc 管理菜单

菜单定义保存在 `scripts/tui/menus.json`，由 Windows
PowerShell 渲染器和 Linux `scripts/linux_tui.py` 共同读取。Linux 使用标准库 curses，
不要求安装 PowerShell 或新增第三方 TUI 框架。默认 `tc` 打开全屏菜单，支持方向键、
Enter、Home/End、H 帮助、V 详情、R 刷新、Esc/0 返回及结果分页。
`TERM=dumb` 或显式 `tc --text` 使用兼容文本模式；只读 CLI 保持可脚本化。

Linux 后端接入当前 runtime、白名单、执行记录、执行环境、命令规则、图片/附件、代理、
Agent 来源和私有 Key 管理。配置显示为 **next_start**，保存不代表运行实例已应用。
新增配置写入使用文件变化检查、原文备份和 prepared/committed 审计回执；Key 值只在
私有凭据文件与私有原文备份内，不进入命令参数、界面输出或审计 JSON 正文。

平台差异：Linux 使用官方受管后台 runtime，SSH 退出不会停止服务；不创建 Windows 窗口。
Key 保存到工作区外的私有文件。Tunnel 浏览器界面通过 SSH 端口转发访问；附件下载支持
off/direct，不把 Windows Clash Verge 专用方式搬到 Linux。启动设置管理本机程序路径，
不声称实现 Windows Supervisor 全部恢复参数或开机自启。

升级已有的受管 `tc` 使用 `scripts/install_linux_tui.py`，必须逐一提供已核对的旧配置、
manager、入口及管理脚本 SHA256，并明确原有三个能力开关。安装器保留原始文件和持久回执，
把新版界面放入独立版本目录；中途失败恢复已修改的文件，**不启动、停止或重启服务**。
不能用旧简易菜单的测试结果代替本次 curses/PTY 和升级验收；正式安装状态以本轮独立记录为准。

## 先前的 tc 文本入口

另提供独立的 `scripts/linux_admin.py`，兼容现有 0.19.0 安装。它是 SSH 文本管理入口，
无需重装服务包，也不会自动开启普通命令、external grants 或热重载。

对于已配置 `formal/tunnel.json` 和对应 `formal/manage.py` 的实例，使用安装了服务包的 Python：

```sh
/absolute/service/venv/bin/python -I scripts/linux_admin.py \
  --config "$HOME/.config/tiancheng-mcp/formal/tunnel.json" \
  --manager "$HOME/.config/tiancheng-mcp/formal/manage.py" install
```

安装只新建 `formal/admin-menu/linux_admin.py` 和 `~/.local/bin/tc`，已有入口不覆盖。
脚本保存在正式配置目录的现有拒绝边界内；每次启动从私有配置读取当前 Python 路径，服务升级后
不必把短命令锁定到旧 venv。请确认登录 shell 的 PATH 包含 `~/.local/bin`。

```sh
tc                 # 旧安装为编号文本菜单；新版安装后为正式 TUI
tc status          # 本机 manager 状态，不等于真实 MCP 往返验证
tc policy          # 白名单菜单
tc policy-list     # 查看保存的规则
tc validate        # 校验保存的策略文件
tc explain /absolute/path --operation read
tc records         # 最近执行记录；使用正式 runtime_root 下的 XDG 状态目录
tc settings        # 进入统一设置 TUI（主入口）
tc settings list   # 脚本化只读目录
tc settings find media
tc settings explain media.exports
tc settings diff
tc settings validate
```

`tc settings` 会进入统一设置 TUI；`list/find/explain/diff/validate` 是给脚本和诊断用的
只读接口，不替代原来的菜单操作。它们只读现有 launcher、权限、命令、执行环境、Agent、
媒体、记录和持久化设置，不创建第二份配置。运行实例无法离线确认时会返回
`runtime_unknown`，不会猜测 active 值；查询只显示脱敏后的描述。

白名单菜单提供查看、新增、编辑、启用/禁用、删除、路径权限测试和校验。
每次保存前显示变更；输入“保存”才会提交，并检查文件是否在预览后改变。
保存会保留 `.bak`、独立原文备份以及 prepared/committed 审计回执，管理状态在
`runtime_root` 同级的 `tc-admin` 私有目录中。回执提交失败会明确报告“策略已保存”，不会伪装为取消。

**保存不会自动重载或重启服务。** 可在客户端请求 `access_policy_reload` 应用；也可在菜单选择
“重启/应用已保存策略”，确认没有活跃 job、受管进程及 Agent，再输入完整确认短语。
停止和重启要求交互终端；脚本不会从本机 ready 状态推断业务空闲。

白名单不改变 `external_*` 工具是否注册：未开启 external grants 时，授权目录仍可供符合
read/write 权限的 Agent 会话使用，外部文件工具需按原有启动配置另外启用。
