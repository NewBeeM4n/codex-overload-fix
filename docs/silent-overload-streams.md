# Silent overload streams: HTTP 200, empty Content-Type

This note documents one failure mode that the relay did not handle before December 2026:
the upstream sometimes drops a `/responses` request while answering **HTTP 200 with an
empty `Content-Type`**, a short SSE prelude of placeholder events, and no
`response.completed`. Codex retried to its own limit, then surfaced
`Selected model is at capacity. Please try a different model.` The relay log looked like a
transport problem (`stream ended: eof; terminal=none`), so the capacity error never
reached anything that could retry it.

This is an extension of the general overload story in the root README. Read that first:
the refusal itself is an SSE `error` event inside an HTTP 200 stream, which is why status
code based retries cannot see it.

## Symptom

- `Reconnecting… 1/5 … 5/5`, then the capacity message. `/compact` fails the same way.
- Requests are large, but not always above the size cliff: the case below was
  410,197 B / 403 items, and it still failed most turns.
- Relay log: `attempt 1: ok, streaming`, then a few kilobytes forwarded, then
  `stream ended: eof; terminal=none; ... elapsed=8.7s-14.8s`, `not replayed`.

~~~text
2026-12-09 10:20:59 [3258] POST /responses (406732B) | model=gpt-6.2-sol effort=high input=410197B/403it(msg:user=116830,msg:developer=114540,additional_tools=84420,reasoning=81434)
2026-12-09 10:21:02 [3258] attempt 1: ok, streaming
2026-12-09 10:21:14 [3258] stream ended: eof; terminal=none; forwarded=4737B; elapsed=12.6s; code=none; retry_after=0s; skipped_events=0; not replayed
~~~

`terminal=none` means the relay saw no `response.completed` / `response.failed` /
`error` event before the close. It is not proof of overload on its own, which is why the
old code deliberately did not replay EOF. The problem is that the prelude contained only
**placeholder** events — nothing had been shown to the user — and the relay had already
treated those as real output.

Once a header-less stream passes the first-chunk guard, the relay keeps inspecting it
after committing, so `terminal=` distinguishes normal completion, a silent drop and a
post-commit overload there too.

## Why the old relay forwarded a dead stream

Two independent paths led to the same outcome.

1. **Empty `Content-Type` bypassed SSE inspection.** `attempt()` only parsed SSE when the
   header contained `text/event-stream`; otherwise it committed and forwarded the body
   byte-for-byte. A dropped stream arriving without a content type therefore went straight
   to Codex, and the relay never saw the `server_is_overloaded` event inside it.
2. **Placeholder events counted as output.** When the stream did carry a content type, the
   prelude still began with events like these:

   ~~~text
   data: {"type":"response.created","response":{"output":[]}}
   data: {"type":"response.output_item.added","item":{"type":"message","role":"assistant","content":[], ...}}
   data: {"type":"response.output_item.added","item":{"type":"reasoning", ...}}
   data: {"type":"response.content_part.added", ...}
   ~~~

   The classifier deferred only the exact empty-message shape it knew. A message item with
   any additional field, a reasoning item, or a content-part event committed the attempt.
   Once committed, EOF must be surfaced without replay — so the dead stream reached Codex.

3. **The retry hint could eat the whole budget.** When the drop did surface as an
   `error`/`response.failed` event, the embedded `Retry-After` was 319-369 seconds. The
   relay honoured it verbatim (`delay = max(backoff, retry_after)`), sleeping away the
   entire 300 s `--total-budget` in one wait.

## What the patch does

All five changes are confined to `relay/relay.py`; forwarding remains byte-transparent and
nothing is inspected after the first committed output.

- **Empty `Content-Type` is treated as SSE — behind a frame guard.** If the header is
  absent or empty, the prelude is parsed as SSE so an embedded overload event can be
  recognized, but only when the first bytes actually open with an SSE frame
  (`data:` / `event:` / `id:` / `retry:` / `:` comment). That guard was suggested by
  @x-rush on PR #11. A header-less body that does not look like SSE, a response with a
  non-SSE content type, or a non-identity `Content-Encoding` is still committed
  untouched.
- **Placeholder events defer instead of committing.** Deferred shapes:
  `response.output_item.added` with an assistant `message` whose `content` is empty or
  missing (regardless of extra fields), a `reasoning` item, `response.content_part.added`,
  and `response.reasoning_summary_part.added`. The first event that carries actual output,
  or any unknown event, still commits immediately.
- **Early EOF before output is retryable.** If the stream closes before anything was
  forwarded to the client, the attempt is replayed instead of returned as `502`. This is
  only reachable pre-commit; a committed stream is never replayed.
- **`Retry-After` can be capped, opt-in only.** New option `--retry-after-cap SECONDS`
  bounds the hint before the next attempt. It is **off by default**: without the flag
  the hint is honoured as-is, even when it exceeds the remaining budget, matching the
  preference stated in issue #9. Passing e.g. `--retry-after-cap 30` explicitly trades
  retrying sooner than the server asked for many more cheap retries inside the bounded
  `--total-budget` window; the log line records when a hint was capped.

Example: with `--retry-after-cap 30`, an embedded `retry_after=319s` becomes a 30 s
wait followed by another attempt, instead of one sleep that outlives the budget.
Without the flag, behaviour is unchanged from before this patch.

## Validation

Fixture tests (in `tests/test_relay.py`, stdlib only):

- `test_empty_content_type_hidden_failure_is_retried`
- `test_empty_content_type_with_output_is_not_replayed`
- `test_empty_content_type_non_sse_body_is_forwarded_untouched` (frame guard)
- `test_looks_like_sse_start`
- `test_placeholder_output_events_do_not_commit_before_output`
- `test_retry_after_hint_is_capped_only_when_opted_in`
- `test_retry_after_hint_is_honoured_by_default`

Field evidence from the machine that reported the issue (sanitized):

- A fresh session returned `PONG` after three overload retries that were previously
  surfaced as dead streams.
- A 263,733 B / 363-item thread answered `OK2` after six connect errors (`SSLEOFError`),
  one `retryable (overload) retry_after=319s` (capped to 30 s with the cap opted in), then `attempt 8: ok,
  streaming`. The CLI printed the reply and the rollout recorded `task_complete`.
- Independently verified by @x-rush on macOS (PR #11, 2026-12-15): before the patch a
  `retry_after` of ~375 s exhausted the budget after a single attempt; with the patch
  (and the cap opted in) attempts 1-5 retried and attempt 6 streamed successfully,
  other requests recovering on attempt 2-3. The SSE frame guard above is their
  suggestion.
- After those successful turns the log can still show
  `stream ended: client closed; terminal=none` because the client closes once it has the
  completion. That line alone is not a failure; the authoritative signal is the CLI reply
  plus the rollout's `task_complete`.

Run the suite yourself:

~~~powershell
python -m unittest discover -s tests
~~~

## Limitations and honest tradeoffs

- This does not add capacity. It turns a silent, unretryable drop into a bounded retry.
  If the account is genuinely throttled for a long window, retries still end in the
  capacity event after the budget is spent.
- Replaying a pre-output EOF assumes nothing visible was produced. No output is duplicated
  because nothing was forwarded, but the upstream may still have processed the abandoned
  POST server-side. The old code chose the opposite tradeoff (never replay EOF); this
  patch assumes the accepted-then-dropped pattern is more common than a slow accepted
  request that will still answer on the same connection, which has not been observed.
- Treating an empty content type as SSE could delay a rare non-SSE body that arrives
  without a content type *and* happens to start with an SSE frame prefix; the frame
  guard forwards anything else untouched. Ordinary JSON responses carry
  `application/json` and are unaffected either way.
- Capping `Retry-After` retries sooner than the server asked, which is why it is
  opt-in and off by default. Leave it off to respect longer hints exactly, at the
  cost of fewer attempts inside the same budget.