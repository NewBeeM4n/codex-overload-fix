# 长线程瘦身：当历史本身就是负载

> **警告：本文描述的是离线修改 Codex 会话记录的应急手段，属于非官方、不受支持的路径。**
> 仓库维护者明确建议不要改动聊天数据库和会话元数据（见 `AGENTS.md`）。请优先使用
> 客户端自带的 `/compact` 或新开会话。只有在「中继已能正常重试，但这条线程每条消息
> 都稳定耗尽重试预算」时，才考虑本文。操作前必须完整备份；老消息会从界面历史中消失，
> 这是不可逆的用户可见代价。

## 什么时候值得考虑

- 中继日志里每条请求都显示很大的 input，例如：

  ~~~text
  POST /responses (406732B) | model=gpt-6.2-sol effort=high input=410197B/403it(msg:user=116830,msg:developer=114540,additional_tools=84420,reasoning=81434)
  ~~~

  其中 `msg:user` 的字节数随轮次持续增长，说明历史用户消息被反复重发。
- `/compact` 也失败，客户端无法自救。
- **先确认不是工具的锅**：`additional_tools` 很大时，按 [大工具回显说明](large-tool-echoes.md)
  关闭未使用的连接器/技能；仅开新会话不会移除工具定义。新会话若请求仍很小且可用，
  就不要动旧线程。

## 原理

Codex 的线程可能由多个 rollout 分段（`sessions/YYYY/MM/DD/rollout-*.jsonl` 或
`.jsonl.zst`）组成，由引擎按 `session_meta` 串成一条历史：

- `session_meta.payload.session_id` 是线程 id；
- 每个分段有自己的 `history_base`，指向父分段并给出
  `end_ordinal_exclusive` 与 `end_byte_offset`；
- 分页历史还会写入 `thread_history_1.sqlite`（`thread_items`、`thread_turns`、
  `thread_history_projection_state`），**按分段 id 而不是线程 id 建键**。

这意味着：只删线程 id 的行没有用；只过滤 rollout 文件、不清数据库投影，请求体也不会变小。
两者必须同时处理，且分段偏移必须与过滤后的实际字节数一致，否则启动时报
`invalid paginated history lineage ...`。

## 步骤（不保证适用于你的版本，请自行判断）

1. **完全退出 Codex**，确认 `tasklist` 里没有 `codex.exe`；否则线程写锁会导致失败。
2. **备份整个 `sessions` 目录和两处数据**：`thread_history_1.sqlite`（约 5 GB 时不要
   整库复制，可导出涉及的行）以及 `state_5.sqlite` 中指向该线程的 `rollout_path`。
   备份必须放在 `sessions` 树之外，不能把原文件移走——移动分段文件会被引擎判定为
   “missing source rollout”。
3. **逐段过滤**（从最老到最新）：`.zst` 用流式解压，保留第一行 `session_meta` 和所有
   非目标记录，只丢弃「`response_item` + `message` + `role: user` 且早于截断日期」的
   记录。不要改动其他事件类型，否则会破坏回合结构。
4. **修正分段偏移**：对每个子分段，把 `history_base.end_byte_offset` 设为父分段过滤后
   的**实际字节数**。若偏移写错，文件会被读坏（我们遇到过 seek 错位导致前缀重复），
   建议采用「先写文件、再按最终大小回填，迭代到不动点」的方式。
5. **清除分页历史投影**：在 `thread_history_1.sqlite` 中删除该线程 id **以及每一个
   分段 id** 对应的 `thread_items` / `thread_turns` / `thread_history_projection_state` 行。
   下次成功启动时引擎会按瘦身后的 rollout 重建。
6. **恢复验证**：用 CLI 挂到该线程发一条短消息，确认 relay 日志里的 `input=...B/...it`
   明显下降，rollout 出现新的 `task_complete`。随后再用桌面端打开，执行一次
   `/compact` 固化。

## 风险清单

- 旧消息不再出现在界面历史中（文件备份里仍在）。
- 偏移或元数据写错会导致线程无法加载；有备份才有退路。
- 不同 Codex 版本的分段格式、`history_mode` 命名可能不同；本文基于
  `history_mode: "paginated"` 的样本。
- 这不是修复容量问题的必要条件。中继补丁能让大多数线程在容量波动中重试成功；
  只有历史体积本身失控时，瘦身才有意义。