[手册目录](README.md) · [运行维护](operations.md)

# 网页桥接（不经 OpenAI Tunnel）

用不了自定义 MCP 插件时（例如 ChatGPT Business 的普通成员没有创建权限），可以让 GPT 在 Work 模式里**用代码直接调用 tc**。tc 以 Streamable HTTP 提供 MCP，经 frp 和你自己服务器上的 nginx 挂到公网 HTTPS。

```
GPT（Work 模式，用 curl / Python 发请求）
  → https://<你的域名>/<随机路径>/mcp       nginx：TLS、写入真实来源 IP、限速
  → frps（服务器 127.0.0.1:<转发端口>）
  → frpc（本机，随桥接启动）
  → tc HTTP（本机 127.0.0.1:18765）
```

每个请求要依次通过三道检查：

1. **随机路径**：路径不对返回 404，不留记录。
2. **IP 临时授权**：来源 IP 不在授权列表里时返回 403，同时把这个 IP 记进"待批准"列表。来源 IP 只认 nginx 写入的 `X-Real-IP`，nginx 会覆盖调用方自己带的值。
3. **Bearer 密钥**：只保存哈希，有有效期，可以随时作废。

授权页只监听本机 `127.0.0.1:18766`，不经过 frp，公网访问不到。

## 前提

- 一台有公网 IP 的服务器，装好 nginx 和 frps，并有一个已签好证书的域名。
- 本机安装与 frps **相同版本**的 frpc。
- 这条路径**不需要** OpenAI Tunnel、Tunnel Key 或 ChatGPT 插件。

## 服务器配置

frps 只需要放行一个转发端口，转发出来的端口应只绑定在服务器本机：

```toml
proxyBindAddr = "127.0.0.1"
allowPorts = [{ single = <转发端口> }]
transport.tls.force = true
```

nginx 为这个域名单独建一个站点：

```nginx
server {
    server_name <你的域名>;
    client_max_body_size 16m;
    location / {
        proxy_pass http://127.0.0.1:<转发端口>;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;   # 必须：覆盖调用方传来的值
        proxy_set_header X-Forwarded-For "";
        proxy_set_header Connection "";
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
        proxy_buffering off;
    }
    listen 443 ssl;
    # ssl_certificate ... 按现有站点填写
}
```

随机路径可以在授权页随时更换，所以 nginx 不写死路径，整个域名都转给 tc，由 tc 自己判断。

## 本机配置

在 `tc` 主菜单按 **W** 进入网页桥接：

- **5 桥接设置**：公网域名、frps 地址和端口、服务器转发端口、frpc.exe 路径、本机端口、模式（SAFE/DEV）。设置保存在 `config/remote-bridge.json`，已加入 git 忽略。
- **6 设置 frp 令牌**：隐藏输入，保存到 `.env` 的 `FRP_AUTH_TOKEN`。也可以用 Windows 用户环境变量提供。frpc 从环境变量读取令牌，生成的 `frpc.toml` 里不写令牌。

## 日常使用

1. **W → 1** 在新窗口启动桥接（tc HTTP + frpc）。DEV 模式需要输入 `ENABLE EXEC` 确认。关闭这个窗口，桥接就会停止。
2. **W → 3** 打开授权页，点"生成新密钥"。页面会显示密钥和一段可以直接发给 GPT 的提示词，**只显示这一次**。
3. 把提示词发给 GPT（Work 模式），让它先列出工具。
4. 第一次请求会返回 403 `ip_not_authorized`。授权页"待批准"列表里会出现它的 IP，并标明它带的密钥是否正确。核对无误后点"批准"，选择时长。
5. 让 GPT 重试。

用完后按 **W → 2** 停止，公网入口会立即断开。**W → 4** 从公网完整走一遍链路做检查，这个检查不会把本机 IP 加进待批准列表。

## 风险与建议

- **密钥会留在聊天记录里。** 建议有效期设短一些；怀疑泄露时，在授权页点"作废密钥"或"生成新密钥"，旧密钥立即失效。
- **IP 授权尽量设短。** GPT 的出口 IP 可能会变，变了以后重新批准即可。"直到撤销"只在确实需要时使用。
- **DEV 模式会把命令执行暴露到公网。** 只要拿到密钥、且 IP 已被批准，就能在这台电脑上执行白名单内的命令，并访问已授权的外部目录。tc 不是操作系统级沙箱。只需要文件读写时，用 SAFE 模式。
- 授权页带有 Host、Origin 和 CSRF 校验，但它对本机所有程序可见。不要用 frp 或其他方式转发授权页端口。

## 排查

| 现象 | 检查 |
| --- | --- |
| 公网返回 502 | 桥接没有运行或 frpc 没连上；看 `state/remote-bridge-frpc/frpc.log` |
| 公网返回 nginx 的 404 页面 | nginx 没有转发到转发端口，或转发端口被其他程序占用 |
| 403 `client_ip_unavailable` | nginx 没有设置 `X-Real-IP` |
| 403 `ip_not_authorized` | 在授权页批准该 IP |
| 401 `token_*` | `missing`：没带密钥；`invalid`：密钥不对；`expired`：密钥过期；`unset`：还没生成密钥 |
| 启动时报 ACL / private boundary | `state/remote-bridge/` 必须由 tc 自己创建；请停止桥接，检查目录归属和访问权限，保留已有授权数据 |
