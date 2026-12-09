# Slimming a very large thread: when history is the payload

> **Warning: this describes offline surgery on Codex session records. It is unofficial and
> unsupported.** The repository guidance (`AGENTS.md`) says not to modify chat databases or
> session metadata. Prefer the built-in `/compact` or a new conversation. Only consider
> this when the relay retries correctly but one thread still exhausts the retry budget on
> every turn. Back up everything first; old messages will stop appearing in the UI, and
> that is an irreversible user-visible tradeoff.

## When it is worth considering

- Every request in the relay log is large, and `msg:user` keeps growing across turns:

  ~~~text
  POST /responses (406732B) | model=gpt-6.2-sol effort=high input=410197B/403it(msg:user=116830,msg:developer=114540,additional_tools=84420,reasoning=81434)
  ~~~

- `/compact` also fails, so the client cannot recover by itself.
- **Rule out tools first.** If `additional_tools` dominates, disable unused
  connectors/skills as described in [large tool echoes](large-tool-echoes.md). If fresh
  conversations are fine, leave the old thread alone.

## Why filtering files alone is not enough

A thread can span multiple rollout segments (`sessions/YYYY/MM/DD/rollout-*.jsonl` or
`.jsonl.zst`) chained by `session_meta.history_base`. Paginated history is also projected
into `thread_history_1.sqlite` (`thread_items`, `thread_turns`,
`thread_history_projection_state`), keyed by **segment id**, not thread id. Deleting rows
for the thread id alone changes nothing; filtering only the files while leaving the
projection in place also changes nothing. Both must be handled, and every child segment's
`history_base.end_byte_offset` must equal the parent's size after filtering, or startup
fails with `invalid paginated history lineage ...`.

## Outline of what was done (not guaranteed for your version)

1. Fully quit Codex; confirm no `codex.exe` remains (the thread writer lock).
2. Back up the whole `sessions` tree and the two SQLite databases (or export the relevant
   rows). Keep backups outside the `sessions` tree: moving segment files away is what
   triggers "missing source rollout".
3. Filter each segment oldest to newest: keep the first `session_meta` line and every
   non-target record; drop only `response_item` + `message` + `role: user` entries older
   than a cutoff date. Do not drop other event types.
4. Fix offsets: set each child's `history_base.end_byte_offset` to the parent's actual size
   after filtering. Iterate until the value stops changing (a bad seek once duplicated a
   file's prefix in our run).
5. Delete the projection rows for the thread id **and every segment id** in
   `thread_history_1.sqlite`. The engine re-projects from the trimmed rollouts on the next
   successful start.
6. Verify by resuming the thread through the CLI and checking that the relay log's
   `input=...B/...it` dropped and a new `task_complete` appears. Then run `/compact` once
   in the desktop client.

## Risks

- Old messages disappear from the UI history (they remain in the backups).
- A wrong offset or metadata edit can make the thread unloadable; backups are the only
  way back.
- Segment formats and `history_mode` names can change between Codex versions; this was
  observed on `history_mode: "paginated"`.
- This is not required to fix capacity failures. The relay patch lets most threads ride
  through capacity waves; slimming matters only when the history itself is the load.