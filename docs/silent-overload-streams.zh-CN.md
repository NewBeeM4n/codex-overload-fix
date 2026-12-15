# 静默满载流：HTTP 200 + 空 Content-Type

本文记录 2026 年 12 月之前中继没有覆盖的一种失败形态：上游在丢弃 `/responses` 请求时，
有时会返回 **HTTP 200、空 `Content-Type`**，正文只有一段由占位事件组成的 SSE 前导，
随后没有 `response.completed` 就断开。Codex 自己的重连到 5/5 后，弹出
`Selected model is at capacity. Please try a different model.`；中继日志看起来只是传输问题
（`stream ended: eof; terminal=none`），真正的满载信号从未进入任何可重试的路径。

这是根 README 里「满载是 200 流里的 error 事件」这一结论的延伸，建议先读根 README。

## 现象

- `正在重新连接… 1/5 … 5/5`，之后是容量报错；`/compact` 同样失败。
- 请求体偏大，但不一定越过体积悬崖：下面这份样本是 410,197 B / 403 项，多数回合仍失败。
- 中继日志：`attempt 1: ok, streaming`，转发了几 KB，然后
  `stream ended: eof; terminal=none; ... elapsed=8.7s-14.8s`、`not replayed`。

~~~text
2026-12-09 10:20:59 [3258] POST /responses (406732B) | model=gpt-6.2-sol effort=high input=410197B/403it(msg:user=116830,msg:developer=114540,additional_tools=84420,reasoning=81434)
2026-12-09 10:21:02 [3258] attempt 1: ok, streaming
2026-12-09 10:21:14 [3258] stream ended: eof; terminal=none; forwarded=4737B; elapsed=12.6s; code=none; retry_after=0s; skipped_events=0; not replayed
~~~

`terminal=none` 表示断开前没有看到 `response.completed` / `response.failed` / `error`
事件。它本身不是满载的证据，所以旧代码有意不重放 EOF。问题在于：前导里只有**占位**
事件，用户还什么都没看到，而旧中继已经把它当成真实输出提交了。

无 Content-Type 的流只要通过了首块判定，提交后仍会继续被解析，因此 `terminal=`
同样能区分正常完成、静默断流和提交后过载。

## 旧版为什么会把死流转发给客户端

两条独立路径导致同一结果。

1. **空 `Content-Type` 绕过了 SSE 解析。** `attempt()` 只有在头里包含
   `text/event-stream` 时才解析 SSE，否则直接提交并原样转发。没有 content type 的
   断流因此直达 Codex，中继看不到里面的 `server_is_overloaded` 事件。
2. **占位事件被当成输出。** 即使带了 content type，前导通常长这样：

   ~~~text
   data: {"type":"response.created","response":{"output":[]}}
   data: {"type":"response.output_item.added","item":{"type":"message","role":"assistant","content":[], ...}}
   data: {"type":"response.output_item.added","item":{"type":"reasoning", ...}}
   data: {"type":"response.content_part.added", ...}
   ~~~

   旧分类器只放过它认识的那个「精确空消息形状」。消息项多出任何字段、reasoning 项、
   content part 事件都会触发提交；提交之后 EOF 只能原样上抛，死流就到达了 Codex。
3. **重试提示会吃光预算。** 当断流以 `error` / `response.failed` 事件出现时，内嵌的
   `Retry-After` 是 319–369 秒。旧代码照单全收（`delay = max(backoff, retry_after)`），
   一次等待就耗尽 300 秒的 `--total-budget`。

## 补丁做了什么

全部五项改动都在 `relay/relay.py`；转发仍然字节透明，一旦提交，后续字节不再检查、不再重放。

- **空 `Content-Type` 按 SSE 处理——但加了帧头护栏。** 头缺失或为空时按 SSE 解析前导，
  便于识别内嵌的满载事件；但前提是正文开头确实是 SSE 帧
  （`data:` / `event:` / `id:` / `retry:` / `:` 注释行）。该护栏由 @x-rush 在 PR #11
  中提出。不像 SSE 的无头正文、非 SSE 的 content type，或非 identity 的
  `Content-Encoding`，仍然原样提交。
- **占位事件改为不提交。** 不提交的形状：`response.output_item.added` 中 content 为空
  或缺失的 assistant `message`（不再要求字段集合精确匹配）、`reasoning` 项、
  `response.content_part.added`、`response.reasoning_summary_part.added`。
  第一个携带真实输出的事件、或任何未知事件，仍然立即提交。
- **输出前的 early EOF 可以重试。** 流在向客户端转发任何字节之前就断开，则重放本次
  尝试，而不是返回 `502`。该路径只在提交前可达；已提交的流永不重放。
- **`Retry-After` 可封顶，但默认关闭、需显式开启。** 新增参数
  `--retry-after-cap 秒数`，限制两次尝试之间对提示的等待。**默认关闭**：不传该参数时
  提示照单全收，即使超过剩余预算，与 issue #9 中维护者的偏好一致。显式传
  `--retry-after-cap 30` 时，才用「比服务器要求更早重试」换取 `--total-budget` 窗口内
  更多次廉价重试；日志会记录提示被截断。

示例：开启 `--retry-after-cap 30` 时，内嵌 `retry_after=319s` 会等待 30 秒后再次尝试，
而不是一次睡到超出预算。不传该参数时，行为与补丁前完全一致。

## 验证

夹具测试（`tests/test_relay.py`，只用标准库）：

- `test_empty_content_type_hidden_failure_is_retried`
- `test_empty_content_type_with_output_is_not_replayed`
- `test_empty_content_type_non_sse_body_is_forwarded_untouched`（帧头护栏）
- `test_looks_like_sse_start`
- `test_placeholder_output_events_do_not_commit_before_output`
- `test_retry_after_hint_is_capped_only_when_opted_in`
- `test_retry_after_hint_is_honoured_by_default`

报告问题的机器上的实测（已脱敏）：

- 新会话在 3 次原本会表现为死流的满载重试后返回 `PONG`。
- 一个 263,733 B / 363 项的长线程在 6 次连接错误（`SSLEOFError`）、1 次
  `retryable (overload) retry_after=319s`（开启封顶后截断为 30 秒）之后，于
  `attempt 8: ok, streaming` 成功返回 `OK2`；CLI 打印了回复，rollout 记录了
  `task_complete`。
- @x-rush 于 2026-12-15 在 macOS 上独立验证（见 PR #11）：补丁前约 375 秒的
  `retry_after` 让预算在 1 次尝试后耗尽；应用补丁并开启封顶后，第 1–5 次尝试可重试、
  第 6 次成功流式返回，其他请求在第 2–3 次恢复。上面的 SSE 帧头护栏即他的建议。
- 成功回合结束后，日志仍可能显示
  `stream ended: client closed; terminal=none`，因为客户端拿到完整回复后会先关闭连接。
  这一行本身不是失败证据；以 CLI 输出和 rollout 的 `task_complete` 为准。

自行回归：

~~~powershell
python -m unittest discover -s tests
~~~

## 局限与诚实的取舍

- 这不增加服务端容量，只是把「静默、不可重试的断流」变成「有界重试」。如果账号确实
  被长时间限流，预算用完后仍会看到容量事件。
- 重放输出前的 EOF 假定上游没有产生任何可见输出。因为一个字节都没转发，不会出现
  重复输出；但被放弃的 POST 仍可能已在服务端被处理。旧代码选择了相反的取舍
  （EOF 一律不重放）；本补丁假定「接受后丢弃」比「慢请求还能在同一连接上回复」更常见，
  后者尚未观察到。
- 把空 content type 当 SSE 解析，可能拖慢极少数「不带 content type、且开头恰好长得像
  SSE 帧」的非 SSE 正文；帧头护栏会把其余情况原样转发。普通 JSON 响应都带
  `application/json`，无论如何都不受影响。
- 封顶意味着比服务器要求更早重试，所以它默认关闭、需显式开启。不开启即严格遵守长
  提示，代价是同一预算内的重试次数变少。