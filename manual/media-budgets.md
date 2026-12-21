# 图片预算（0.20.0）

`read_image` 和 `external_read_image` 支持可选 `timeout_seconds`、`max_source_bytes`、`max_pixels`、`max_output_bytes`、`max_edge`。省略时使用本机默认值；单次覆盖不写回配置，超出部署上限明确拒绝。时间须为正有限数，其他值须为正整数，拒绝布尔值和数值字符串。

| 项目 | 内置默认 | 初始部署上限 |
| --- | --- | --- |
| 总期限 | 30 秒 | 120 秒 |
| 源文件 | 32 MiB | 128 MiB |
| 像素 | 24,000,000 | 96,000,000 |
| 预览输出 | 1 MiB | 4 MiB |
| 原图输出 | 4 MiB | 16 MiB |
| 预览最长边 | 1600 | 4096 |

这些数值是可配置资源预算，不是 CPU 解码性能或真实客户端能接收同等数据量的保证；Windows 与 DE 原生验收分别记录。图片 worker 并发仍为 2。JSON/Base64 响应预算默认 24 MiB，缓存总额 64 MiB、64 项、900 秒；不由调用参数改变。

`max_edge` 仅用于 preview；metadata 不接受 `max_output_bytes`。总期限包括排队，后续结果取回沿用原请求的有效预算，并重新验证当前读取权限和源文件摘要。

本机 `media.image_limits` 包含 `defaults`、`maximum`、`response_bytes`、`cache_bytes`、`cache_items` 和 `result_ttl_seconds`。前两组的字段为 `seconds/source_bytes/pixels/preview_bytes/original_bytes/edge`，其他预算由本机管理员管理。默认值不能超过上限，最大输出经 Base64 与协议预留后必须容纳于响应和缓存预算。

Windows 与 Linux 的 F 菜单“默认值与部署上限”可修改两组图片参数；本机 CLI 示例：

```text
python -m tiancheng_mcp.media_admin --project-root <project> --local <launcher-local> image-limits "{\"defaults\":{\"seconds\":60}}"
```

保存影响 next_start，已有运行实例不自动改变。直接编辑 JSON 时使用正数并保持现有媒体开关；本机 CLI 在验证后原子保存并备份，未通过不会改写配置。

## 文件交换完整性

附件下载仍默认 off。未填写主机时预置精确 `files.oaiusercontent.com`，依据官方 [GPT Actions 文件说明](https://developers.openai.com/api/docs/actions/sending-files) 中的示例；这不证明其他 MCP 客户端使用相同主机，也不把 Actions 的文件配额当作 MCP 配额。已有显式主机列表（包括空列表）保留；其他来源须由本机管理员配置，不允许通配符。

`import_attachment` 支持可选 `expected_size_bytes` 和 `expected_sha256`；提供后在提交前逐项核对，不匹配不创建目标文件。回执始终包含接收字节数与 SHA-256，并明确哪些预期值已校验。下载仍执行 HTTPS 精确主机、逐跳来源/DNS、公网地址和 TLS 原主机检查；拒绝歧义长度/编码头，按实际流式字节限额读取，并关闭每个响应。

文件以原字节独占提交，不覆盖已有文件；导出资源取回再次核对当前权限、大小和摘要。临时导出句柄仍按原生命周期过期；准备链接和返回哈希不等同用户客户端完成下载。跨重启任务/结果能力属于 0.21.0。
