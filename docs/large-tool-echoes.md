# Large tool echoes and retry limits / 大工具回显与重试边界

## November 30, 2026 report / 2026-11-30 报告

[Issue #9](https://github.com/NewBeeM4n/codex-overload-fix/issues/9) reports a roughly 817 KB response.created event echoing tool definitions, followed by server_is_overloaded. In the reporter's environment, a 193841-byte request passed while a 271121-byte request was refused. These are observations from one account and a chain containing CC Switch and a custom provider, not a universal server admission threshold. Repeated refusals in these samples do not establish that retries can never succeed or that admission occurs before model routing.

报告者观察到：约 817 KB 的 response.created 回显工具定义，随后出现 server_is_overloaded；193841 B 请求通过、271121 B 请求被拒。这是单账号、包含 CC Switch 与自定义 provider 的链路上的观察，不是所有账号通用的准入阈值。少量重复拒绝也不能证明重试永远无效，或判定必然发生在模型调度之前。

## Confirmed relay defects / 已确认的中继缺陷

Previously the relay committed after buffering 256 KiB, even if a large setup event had not finished. A later overload could no longer be retried. Separately, diagnostics permanently stopped parsing after an oversized event. Both defects are reproduced with local HTTP/SSE fixtures, without sending real account credentials upstream.

旧版在预读达到 256 KiB 时就开始转发，即使一个大的准备事件尚未收完；后到的过载错误便无法重试。诊断解析器遇到超大事件后还会永久停止解析。这两处已用本地 HTTP/SSE 模拟复现，无需向上游发送真实账号凭证。

## Current behavior / 当前行为

- The default prelude cap is now **1 MiB**. Manual launches may set --prelude-limit (1 to 16777216 bytes). Existing time budgets still apply. Any actual output, reasoning, tool activity or unknown event still commits conservatively. A larger cap is bounded memory per concurrent request, not unlimited buffering.
- If the cap forces forwarding, the log records prelude_cap_hit. No subsequent error causes the relay to replay that POST.
- Diagnostic framing retains at most 256 KiB of event data, discards an oversized event through its actual blank-line delimiter, and resumes at the next event. It never treats a fragment of a discarded event as a new event. The summary includes skipped_events, an allowlisted error code and retry_after seconds. Oversized error events themselves cannot be classified by diagnostics; none is not proof of success.
- Overload error.headers retry-after (seconds or HTTP date) and retry-after-ms (milliseconds) are read for both bare error and response.failed envelopes. The longest valid HTTP/event delay wins, bounded to one day. Invalid/nonfinite/negative hints do not schedule negative or unbounded waits. Hints do not distinguish overload from size-based admission; the relay does not infer a cause from their length.
- Server delays are honored within the total budget, even when longer than the local backoff maximum. If the budget expires first, the original status, headers and SSE body are returned without another attempt. Scheduling metadata never becomes a synthetic HTTP header. Cancellation and no replay after output remain in force.
- The dashboard shows maximum request bytes and estimated tool bytes within its current log window, plus observed terminal outcomes and cap hits. Unrecognized/missing terminal events are counted separately from completion. Tool bytes are a reserialized JSON estimate, not an exact wire-byte measurement; compressed body bytes and decoded tool estimates are not directly comparable.

对应中文说明：

- 默认预读上限改为 **1 MiB**；手动启动可用 --prelude-limit 调整（1 至 16777216 字节），原有时间预算继续生效。有实际输出、推理、工具活动或未知事件时仍保守地开始转发。提高上限会增加每个并发请求的内存占用。
- 达到上限而开始转发会记录 prelude_cap_hit；之后出现错误也不会重发该 POST。
- 诊断解析器最多保留 256 KiB 的事件数据，超大事件会被丢弃至真正的空行分隔符，然后恢复解析下一事件，不会把半截 JSON 当新事件。摘要记录跳过事件数、白名单错误码和重试等待秒数；超大错误事件本身仍可能无法识别，terminal=none 不代表成功。
- 读取裸 error 或 response.failed 中 error.headers 的 retry-after / retry-after-ms，与 HTTP 头取最长有效等待值，最长一天；不因长退避就推断为体积拒绝。
- 退避仍受总预算约束；服务端要求等待比剩余预算长时，预算到期后返回原始错误，不提前重发，不注入 HTTP 头。取消与输出后禁止重放的规则继续生效。
- 面板增加当前日志窗口内的最大请求体积、工具体积估算、已观察到的结束状态与预读上限触发次数。工具体积是重新序列化的 JSON 估算，不能视为精确传输体积；压缩请求字节数与解压后的工具估算不能直接比较。

## What to try / 实际处理建议

Disable unused connectors/plugins and reduce large tool schemas where you control them. Starting a new conversation reduces history, but does not remove tools supplied by configuration. Compare sizes, retry hints and terminal outcomes before assuming another retry will help. The relay never edits tool definitions, request bodies, account credentials or chat databases. No automatic warning threshold is assigned to 200 KB: the available evidence does not establish one.

优先关闭未使用的连接器/插件；能控制工具定义时再精简 schema。开新会话只减少历史，不会移除配置携带的工具。结合体积、退避与结束状态判断，不要把重试成功当保证。中继不会自动修改工具定义、请求体、账号凭证或聊天数据库，也不会把 200 KB 写成通用报警阈值。

The October 23 findings and the November 16 Tibo post remain dated historical context; neither guarantees current behavior for every account. This change repairs the relay's handling of large echoes, not the upstream admission policy.

10 月 23 日实测及 11 月 16 日 Tibo 帖子保留为有日期的历史背景，不保证所有账号当前表现。本次修复的是大回显处理，而非服务端准入策略。
