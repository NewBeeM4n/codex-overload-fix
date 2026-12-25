# Capacity errors after HTTP 200

[简体中文](silent-overload-streams.zh-CN.md)

In the Ubuntu trace from [#13](https://github.com/NewBeeM4n/codex-overload-fix/issues/13), the client received a WebSocket 426 and fell back to HTTP successfully. The upstream returned 200 without `Content-Type`. The stream then sent `response.created`, `response.in_progress` and `response.metadata` before reporting `server_is_overloaded`. HTTP status alone cannot establish whether a turn completed.

## Why the log may show only one attempt

| Log excerpt | Meaning |
| --- | --- |
| `attempt 1: retryable (overload) retry_after=319s` | The relay recognized a refusal. Another attempt requires enough time and attempts left. |
| `retry delay exceeds remaining budget` | The delay exceeds the time left. The default budget is 300 seconds. The relay returns the upstream error when that budget expires. |
| `attempt 2: ok, streaming` | Forwarding started on the second attempt. Look for `terminal=response.completed` to confirm completion. |
| `terminal=none` | The relay saw no terminal event. This alone cannot establish overload. The `sse=no` marker means the body was passed through without SSE inspection. |
| `prelude_cap_hit` | The relay reached its buffer limit and began forwarding. Later overloads are logged without replay. |

For manual launches, add `--total-budget 420` to your existing command if you can wait longer. A five-second first attempt followed by a 319-second delay leaves about 96 seconds for the next attempt. Client cancellation and the attempt limit still apply. Increasing the budget cannot add upstream capacity.

The optional `--retry-after-cap 30` is off by default. It allows another attempt sooner than an embedded SSE hint requests and may increase traffic. HTTP `Retry-After` and `Retry-After-Ms` headers still apply. To honor the full delay, increase the total budget alone.

## When a retry is possible

For a missing or blank `Content-Type`, the relay checks the opening bytes for SSE framing. Recognized streams receive `text/event-stream`, including refusals returned on exhaustion. JSON, compressed responses and unrecognized bodies pass through unchanged.

The relay can buffer known empty messages, empty reasoning summaries and empty text parts. Populated parts, tool calls and unknown output trigger forwarding immediately. After that point, inspection only records diagnostics. EOF alone cannot establish whether the server already processed the POST, so it never triggers a replay. See [#12](https://github.com/NewBeeM4n/codex-overload-fix/pull/12), [large tool echoes](large-tool-echoes.md) and [stalled streams](stalled-streams.md).
