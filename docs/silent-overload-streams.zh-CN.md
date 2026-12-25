# HTTP 200 后仍提示模型满载

[English](silent-overload-streams.md)

[#13](https://github.com/NewBeeM4n/codex-overload-fix/issues/13) 的 Ubuntu 日志显示，WebSocket 收到 426 后，客户端成功切换到了 HTTP。上游随后返回 HTTP 200，没有 `Content-Type`。流中的 `response.created`、`response.in_progress` 和 `response.metadata` 之后，才出现 `server_is_overloaded`。因此，单看 HTTP 状态码无法判断本轮有没有成功。

## 为什么只看到一次尝试

| 日志片段 | 含义 |
| --- | --- |
| `attempt 1: retryable (overload) retry_after=319s` | 中继识别到了明确拒绝。是否能再试取决于剩余预算和尝试次数。 |
| `retry delay exceeds remaining budget` | 等待时间超过剩余预算。默认总预算为 300 秒，预算到期后会返回上游错误。 |
| `attempt 2: ok, streaming` | 第二次尝试开始转发。完成情况看 `terminal=response.completed`。 |
| `terminal=none` | 没有观察到结束事件。仅凭这条日志无法推断满载。带 `sse=no` 的响应未做 SSE 解析。 |
| `prelude_cap_hit` | 预读达到上限，已经开始转发。之后的过载只记录，不重发。 |

手动启动中继时，如果愿意等待更久，可以在原有命令里添加 `--total-budget 420`。上游要求等 319 秒时，若首次请求用时 5 秒，第二次尝试还剩约 96 秒。客户端提前取消或达到最大尝试次数都会终止重试。调整总预算不会增加上游容量。

`--retry-after-cap 30` 是另一个可选参数，默认关闭。它允许中继在 SSE 事件建议的时间前重试，可能增加请求量。即使开启，HTTP 响应头中的 `Retry-After` 和 `Retry-After-Ms` 仍然生效。若只想等足上游建议的时间，调大总预算即可。

## 如何判断能否重试

缺少或留空 `Content-Type` 时，中继会检查开头是否符合 SSE 格式。识别成功后会补上 `text/event-stream`，包括重试耗尽时返回的错误。普通 JSON、压缩响应和其他无法识别的正文保持原样。

空消息、空推理摘要和空文本片段可以暂存。带内容的片段、工具调用和未知输出会立即开始转发。开始转发后只做诊断。仅收到连接结束信号时无法确认服务器是否已经执行请求，因此不会自动重发。更多背景见 [#12](https://github.com/NewBeeM4n/codex-overload-fix/pull/12)、[大工具回显](large-tool-echoes.md)和[断流诊断](stalled-streams.md)。
